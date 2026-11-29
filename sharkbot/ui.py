"""Local web dashboard for the bot.

Security decisions, made deliberately:

* the server binds to **127.0.0.1 by default** — this process can place real
  orders, so it must not be reachable from the network;
* every state-changing request (start / stop / square-off) must carry the
  ``X-Sharkbot: 1`` header. A browser will not attach a custom header to a
  cross-site form post without a CORS preflight, so a random web page cannot
  drive the bot behind the operator's back.
"""

from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .service import BotService, MemoryLogHandler


def _query_int(
    query: dict[str, list[str]], key: str, default: int | None, maximum: int
) -> int | None:
    """Parse one int query param with a default and a hard cap."""
    raw = query.get(key, [""])[0]
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, min(value, maximum))

LOGGER = logging.getLogger("sharkbot.ui")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8777
ACTION_HEADER = "X-Sharkbot"
PAGE_PATH = Path(__file__).resolve().parent / "web" / "index.html"

# Upper bound on POST bodies.  Anything bigger (or malformed) is rejected with
# a proper error instead of being silently swallowed as an empty object.
MAX_BODY_BYTES = 64_000


class _PayloadError(Exception):
    """A request body that cannot be read; carries the HTTP status to send."""

    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
        super().__init__(message)
        self.status = status


class UiServer:
    """Serves the dashboard page and its small JSON API."""

    def __init__(
        self,
        service: BotService,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        page_path: Path | None = None,
        log_handler: MemoryLogHandler | None = None,
    ) -> None:
        self.service = service
        self.page_path = page_path or PAGE_PATH
        self.log_handler = log_handler
        self._httpd = ThreadingHTTPServer((host, port), _make_handler(self))
        self._thread: threading.Thread | None = None
        LOGGER.info(
            "dashboard listening on http://%s:%d/", host, self._httpd.server_address[1]
        )

    # ----------------------------------------------------------------- info
    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    # ------------------------------------------------------------ lifecycle
    def serve_forever(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def start_background(self) -> threading.Thread:
        """Run the server on its own daemon thread (used by tests and the CLI)."""
        thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="sharkbot-ui",
            daemon=True,
        )
        thread.start()
        self._thread = thread
        return thread

    def shutdown(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:  # noqa: BLE001 - shutdown must be idempotent
            pass
        try:
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass

    # ----------------------------------------------------------- operations
    def do_state(
        self,
        chart_window: int | None = None,
        chart_offset_s: int = 0,
        chart_end: float | None = None,
        chart_bucket_s: float = 0.0,
    ) -> dict[str, Any]:
        return self.service.snapshot(
            chart_window=chart_window,
            chart_offset_s=chart_offset_s,
            chart_end=chart_end,
            chart_bucket_s=chart_bucket_s,
        )

    def export_settings(self) -> dict[str, Any]:
        """The complete settings document for the export endpoint."""
        return self.service.export_settings()

    @staticmethod
    def _extract_dict(body: dict[str, Any], key: str) -> dict[str, Any] | None:
        """Pull a nested dict out of a posted body, or ``None`` when invalid."""
        if key not in body:
            return body
        value = body[key]
        return value if isinstance(value, dict) else None

    def do_action(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        if name == "start":
            return self.service.start(live=bool(body.get("live", False)))
        if name == "stop":
            # the dashboard's Stop squares off first; the caller may opt out
            return self.service.stop(square_off=bool(body.get("square_off", False)))
        if name == "square-off":
            return self.service.square_off()
        if name == "reset-pnl":
            return self.service.reset_pnl()
        # All *-settings payloads share one shape: either the values flat at the
        # top level, or wrapped in a same-named object.  The wrap must be a real
        # object — anything else is a client error, never a silent fallback.
        if name in ("params", "order-settings", "ladder-settings", "round-settings",
                    "symbol-settings", "api-settings"):
            key = {
                "params": "params",
                "order-settings": "order_settings",
                "ladder-settings": "ladder_settings",
                "round-settings": "round_settings",
                "symbol-settings": "symbol_settings",
                "api-settings": "api_settings",
            }[name]
            values = self._extract_dict(body, key)
            if values is None:
                return {"ok": False, "message": f"{key} must be an object"}
            handler = {
                "params": self.service.update_params,
                "order-settings": self.service.update_order_settings,
                "ladder-settings": self.service.update_ladder_settings,
                "round-settings": self.service.update_round_settings,
                "symbol-settings": self.service.update_symbol_settings,
                "api-settings": self.service.update_api_settings,
            }[name]
            return handler(values)
        if name == "clear-api-settings":
            return self.service.clear_api_settings()
        if name == "import":
            return self.service.import_settings(body)
        return {"ok": False, "message": f"unknown action {name!r}"}

    def read_page(self) -> bytes:
        try:
            return self.page_path.read_bytes()
        except OSError as exc:
            LOGGER.error("dashboard page missing at %s: %s", self.page_path, exc)
            return (
                b"<!doctype html><title>sharkbot</title>"
                b"<h1>dashboard page missing</h1>"
                b"<p>Expected sharkbot/web/index.html next to the package.</p>"
            )


def _make_handler(ui: UiServer):
    """Build a request handler bound to one :class:`UiServer`."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "sharkbot-ui/1.0"
        timeout = 10.0  # a stalled client must not hold a daemon thread forever

        # -------------------------------------------------------- utilities
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            # keep the dashboard's own polling out of the bot log
            LOGGER.debug("ui %s - %s", self.address_string(), fmt % args)

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the browser navigated away; nothing to do

        def _send_page(self) -> None:
            body = ui.read_page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise _PayloadError("invalid Content-Length") from exc
            if length < 0:
                raise _PayloadError("negative Content-Length")
            if length > MAX_BODY_BYTES:
                raise _PayloadError(
                    f"payload too large ({length} > {MAX_BODY_BYTES} bytes)",
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise _PayloadError("truncated request body")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _PayloadError(f"invalid JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise _PayloadError("JSON body must be an object")
            return payload

        def _host_allowed(self) -> bool:
            """Reject DNS-rebinding attacks: the Host must be a local alias.

            Binding to 127.0.0.1 stops cross-origin ``fetch()``, but a hostile
            domain can resolve to 127.0.0.1 (DNS rebinding) and then reach us
            same-origin, bypassing the X-Sharkbot preflight rule.  Checking the
            Host header closes that hole.
            """
            raw = (self.headers.get("Host") or "").strip().lower()
            if raw.startswith("["):
                hostname = raw.split("]", 1)[0] + "]"
            else:
                hostname = raw.rsplit(":", 1)[0]
            allowed = {"127.0.0.1", "localhost", "[::1]", ui.host.lower()}
            if hostname not in allowed:
                self._send_json(
                    {"ok": False, "message": f"invalid Host header {raw!r}"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def _action_allowed(self) -> bool:
            """Block cross-site form posts: a custom header is required."""
            if self.headers.get(ACTION_HEADER) != "1":
                self._send_json(
                    {
                        "ok": False,
                        "message": (
                            f"missing the {ACTION_HEADER} header — this action is "
                            "only accepted from the dashboard page"
                        ),
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        # ------------------------------------------------------------ routes
        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            if not self._host_allowed():
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send_page()
                return
            if path == "/api/state":
                from urllib.parse import parse_qs

                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                q = parse_qs(query)
                chart_window = _query_int(q, "chart_window", None, 7 * 86400)
                # offset cap mirrors the default retention (7d); chart_earliest
                # is the ground truth bound, so older windows come back empty
                chart_offset_s = _query_int(q, "chart_offset_s", 0, 7 * 86400)
                chart_bucket_s = _query_int(q, "chart_bucket_s", 0, 86400)
                chart_end = None
                raw_end = q.get("chart_end", [""])[0]
                if raw_end:
                    try:
                        chart_end = max(0.0, float(raw_end))
                    except ValueError:
                        chart_end = None
                self._send_json(
                    ui.do_state(
                        chart_window=chart_window,
                        chart_offset_s=chart_offset_s,
                        chart_end=chart_end,
                        chart_bucket_s=chart_bucket_s,
                    )
                )
                return
            if path == "/api/health":
                self._send_json({"ok": True, "running": ui.service.running})
                return
            if path == "/api/settings/export":
                self._send_json(ui.export_settings())
                return
            self._send_json(
                {"ok": False, "message": f"no route {path!r}"},
                status=HTTPStatus.NOT_FOUND,
            )

        def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            if not self._host_allowed():
                return
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/"):
                self._send_json(
                    {"ok": False, "message": f"no route {path!r}"},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            # Read the body BEFORE any early return.  Answering while the request
            # body is still unread leaves bytes in the socket, so on Windows the
            # close turns into an RST and the caller sees ConnectionAbortedError
            # instead of the intended 403 JSON — the rejection becomes invisible.
            try:
                body = self._read_body()
            except _PayloadError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=exc.status)
                return
            if not self._action_allowed():
                return
            name = path[len("/api/"):]
            try:
                result = ui.do_action(name, body)
            except Exception as exc:  # noqa: BLE001 - never crash the server
                LOGGER.exception("dashboard action %s failed", name)
                self._send_json(
                    {"ok": False, "message": f"{type(exc).__name__}: {exc}"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self._send_json(result)

    return Handler
