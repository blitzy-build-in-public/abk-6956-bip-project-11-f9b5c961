"""Transport tier: the HTTP surface of the local employee register.

API route handlers reach the store; an envelope failure goes via _fail, while the
plain-text 404 and the parser-level rejection answer as plain text."""

import argparse
import json
import os
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from socket import AF_INET6
from urllib.parse import parse_qs, urlsplit

from employees import (
    DEFAULT_DATA_FILE, DUPLICATE_MESSAGE, Duplicate, EmployeeStore,
    MUTABLE_FIELDS, NotFound, SORT_FIELDS, STATUS_VALUES, StorageError,
    UNIQUE_MESSAGES, normalize_and_validate)

# Assets and the data file resolve from this module's directory, whatever the cwd.
WEB_DIR = Path(__file__).resolve().parent / "web"

# Keyed by URL segment; name and type come from the value, never from the request.
ASSETS = {
    "app.js": ("app.js", "text/javascript; charset=utf-8"),
    "styles.css": ("styles.css", "text/css; charset=utf-8"),
}

MAX_BODY = 1024 * 1024
DRAIN_CHUNK = 64 * 1024
MAX_DRAIN = 8 * 1024 * 1024
SEARCH_MAX = 100
ID_MAX_DIGITS = 18
ORDER_VALUES = ("asc", "desc")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

JSON_TYPE = "application/json; charset=utf-8"
TEXT_TYPE = "text/plain; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"

# (path pattern, {method: handler name}); a trailing slash matches no route.
ROUTES = [
    (re.compile(r"^/$"), {"GET": "_index"}),
    (re.compile(r"^/api/employees$"), {"GET": "_list", "POST": "_create"}),
    (re.compile(r"^/api/employees/([^/]+)$"),
     {"GET": "_get", "PUT": "_update", "DELETE": "_delete"}),
    (re.compile(r"^/assets/([^/]+)$"), {"GET": "_asset"}),
]


def _stderr(message: str) -> None:
    """Write one diagnostic line to file descriptor 2."""
    os.write(2, f"app.py: {message}\n".encode("utf-8"))


def _safe_field(text: str) -> str:
    """Escape control and non-ASCII text for one line (CWE-117 log forgery)."""
    return text.encode("unicode_escape").decode("ascii")


class EmployeeHandler(BaseHTTPRequestHandler):
    """Frames each request, dispatches it, and writes exactly one response."""

    server_version = "EmployeeRegister"
    sys_version = ""
    timeout = 30  # a silent socket is closed, so a stalled body costs no thread

    # Assigned once at startup and shared by every handler thread.
    store = None

    # Set by _write; framing failures answer themselves, so handlers read it back.
    _sent_status = None

    def do_GET(self):
        """Delegate a GET request to _dispatch, which writes its response."""
        return self._dispatch("GET")

    def do_POST(self):
        """Delegate a POST request to _dispatch, which writes its response."""
        return self._dispatch("POST")

    def do_PUT(self):
        """Delegate a PUT request to _dispatch, which writes its response."""
        return self._dispatch("PUT")

    def do_DELETE(self):
        """Delegate a DELETE request to _dispatch, which writes its response."""
        return self._dispatch("DELETE")

    def __getattr__(self, name):
        """Return the 405 responder for do_* names; else raise AttributeError."""
        # Undeclared verbs reach the route table, so a known path answers 405, not 501.
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def _method_not_allowed(self):
        """Dispatch an undeclared verb; the route table decides 405 or 404."""
        return self._dispatch(self.command)

    def log_message(self, format, *args):
        """Log one sanitised line for a request _dispatch never reached; the
        framework calls it twice for one rejection, so only the first lands."""
        if getattr(self, "_dispatched", False):
            return
        if getattr(self, "_rejected", False):
            return
        self._rejected = True
        _stderr(_safe_field(format % args))

    def send_error(self, code, message=None, explain=None):
        """Answer a parser-level rejection in text, not the HTML page."""
        reason = message or self.responses.get(code, ("Error",))[0]
        self.log_error("code %d, message %s", code, reason)
        self.close_connection = True
        self._write(code, f"{reason}\n".encode("utf-8"), TEXT_TYPE,
                    {"Connection": "close"})

    def _dispatch(self, method: str):
        """Handle one request, write one response and log one line for it."""
        self._dispatched = True
        started = datetime.now()
        self._sent_status = None
        path = self.path  # the target as sent, until urlsplit parses it below
        status = None
        try:
            if not self.request_version.startswith("HTTP/1."):
                self.request_version = "HTTP/1.0"  # so the refusal carries its headers
                return self.send_error(400, "Bad request version")
            try:
                parts = urlsplit(self.path)
            except ValueError:  # a target no parser accepts matches no route
                status = self._send_text(404, "Not found", TEXT_TYPE)
            else:
                path = parts.path
                query = parse_qs(parts.query, keep_blank_values=True)
                status = self._route(method, path, query)
        except NotFound:
            status = self._fail(404, "not_found", "Not found")
        except Duplicate as exc:
            status = self._fail(409, "duplicate", DUPLICATE_MESSAGE, exc.fields)
        except StorageError:
            status = self._fail(500, "storage_error",
                                "The data file could not be written")
        except Exception as exc:  # no traceback ever reaches the client
            _stderr(f"{_safe_field(str(self.command))} {_safe_field(path)}: "
                    f"{exc.__class__.__name__}: {_safe_field(str(exc))}")
            status = self._fail(500, "internal_error", "An unexpected error occurred")
        finally:
            elapsed = (datetime.now() - started).total_seconds() * 1000.0
            # a status the writer never returned still logs a real code
            code = status if status is not None else self._sent_status or 500
            command = _safe_field(str(self.command))
            print(f"{command} {_safe_field(path)} {code} {elapsed:.1f}ms",
                  flush=True)
        return status

    def _route(self, method: str, path: str, query: dict):
        """Resolve the path and method against the route table and run the route."""
        for pattern, methods in ROUTES:
            match = pattern.match(path)
            if match is None:
                continue
            name = methods.get(method)
            if name is None:
                # Allow is the route's own method map, in table order.
                return self._fail(405, "method_not_allowed", "Method not allowed",
                                  extra_headers={"Allow": ", ".join(methods)})
            handler = getattr(self, name)
            # Captured groups are the arguments; a bare pattern offers the query dict.
            if match.groups():
                return handler(*match.groups())
            if handler.__code__.co_argcount == 2:
                return handler(query)
            return handler()
        if path.startswith("/api/"):
            return self._fail(404, "not_found", "Not found")
        return self._send_text(404, "Not found", TEXT_TYPE)

    def _index(self):
        """Serve the single-page shell."""
        text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        return self._send_text(200, text, HTML_TYPE)

    def _asset(self, name: str):
        """Serve one of the two registered assets; any other name is a JSON 404."""
        entry = ASSETS.get(name)
        if entry is None:
            return self._fail(404, "not_found", "Not found")
        text = (WEB_DIR / entry[0]).read_text(encoding="utf-8")
        return self._send_text(200, text, entry[1])

    def _list(self, query: dict):
        """Answer the filtered, sorted collection, validating the query first."""
        # A repeated parameter's first occurrence wins; a blank value is a value.
        search = query["search"][0] if "search" in query else ""
        department = query["department"][0] if "department" in query else None
        status = query["status"][0] if "status" in query else None
        sort = query["sort"][0] if "sort" in query else "id"
        order = query["order"][0] if "order" in query else "asc"
        if (len(search) > SEARCH_MAX or sort not in SORT_FIELDS
                or order not in ORDER_VALUES
                or (status is not None and status not in STATUS_VALUES)):
            return self._fail(400, "invalid_parameter", "Invalid query parameter")
        return self._send_json(200, self.store.list(
            search=search or None, department=department,
            status=status, sort=sort, order=order))

    def _create(self):
        """Validate one payload and persist the new record."""
        payload = self._read_json_body()
        if payload is None:
            return self._sent_status
        records = self.store.list()["employees"]
        fields, errors = normalize_and_validate(payload, records, None)
        rejected = self._respond_to_errors(errors)
        if rejected is not None:
            return rejected
        record = self.store.create(fields)
        return self._send_json(201, record,
                               {"Location": f"/api/employees/{record['id']}"})

    def _get(self, id_text: str):
        """Serve one record, or 404 when no record carries that id."""
        employee_id = self._parse_id(id_text)
        if employee_id is None:
            return self._sent_status
        return self._send_json(200, self.store.get(employee_id))

    def _update(self, id_text: str):
        """Replace every mutable field of one record and persist it."""
        employee_id = self._parse_id(id_text)
        if employee_id is None:
            return self._sent_status
        payload = self._read_json_body()
        if payload is None:
            return self._sent_status
        current = self.store.get(employee_id)
        records = self.store.list()["employees"]
        fields, errors = normalize_and_validate(payload, records, current)
        rejected = self._respond_to_errors(errors)
        if rejected is not None:
            return rejected
        return self._send_json(200, self.store.update(employee_id, fields))

    def _delete(self, id_text: str):
        """Remove one record and answer 204 with no body."""
        employee_id = self._parse_id(id_text)
        if employee_id is None:
            return self._sent_status
        self.store.delete(employee_id)
        return self._send_json(204, None)

    def _respond_to_errors(self, errors: dict):
        """Answer a validation map, or return None so the caller reaches the store."""
        if not errors:
            return None
        for name in errors:
            if name not in MUTABLE_FIELDS:
                return self._fail(400, "invalid_field", errors[name])
        if all(message in UNIQUE_MESSAGES for message in errors.values()):
            return self._fail(409, "duplicate", DUPLICATE_MESSAGE, errors)
        return self._fail(400, "validation_failed", "Validation failed", errors)

    def _parse_id(self, id_text: str):
        """Return a positive ASCII-digit id, or answer 400 invalid_id and None."""
        # int() refuses a very long digit string, so bound the run before it.
        digits = id_text.lstrip("0")
        if (id_text.isascii() and id_text.isdigit() and digits
                and len(digits) <= ID_MAX_DIGITS):
            return int(digits)
        self._fail(400, "invalid_id", "Employee id must be a positive integer")
        return None

    def _read_json_body(self):
        """Return the parsed request object, or None once answered or stalled."""
        media = (self.headers.get("Content-Type") or "").split(";")[0]
        if media.strip().lower() != "application/json":
            return self._invalid_body()
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()):
            # A chunked, missing, repeated or non-numeric length is never read.
            return self._invalid_body()
        # int() refuses a very long digit string: an over-long run is capped.
        digits = lengths[0].lstrip("0")
        if len(digits) > len(str(MAX_BODY)):
            declared = MAX_BODY + 1
        else:
            declared = int(digits or "0")
        try:
            if declared > MAX_BODY:
                self._discard(declared)
                self.close_connection = True  # the response says close, so close.
                self._fail(413, "payload_too_large", "Request body is too large",
                           extra_headers={"Connection": "close"})
                return None
            raw = self.rfile.read(declared)
        except OSError:  # a stalled or vanished client: nothing left to answer
            self.close_connection = True
            return None
        if len(raw) != declared:
            return self._invalid_body()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):  # not UTF-8, JSON, or nested too deeply
            return self._invalid_body()
        if not isinstance(payload, dict):
            return self._invalid_body()
        return payload

    def _invalid_body(self):
        """Answer a framing or parse failure and hand None back to the caller."""
        self._fail(400, "invalid_json", "Request body must be a JSON object")
        return None

    def _discard(self, declared: int) -> None:
        """Drain a bounded part of an oversized body so the client can finish."""
        remaining = min(declared, MAX_DRAIN)
        while remaining > 0:
            chunk = self.rfile.read(min(DRAIN_CHUNK, remaining))
            if not chunk:
                return
            remaining -= len(chunk)

    def _write(self, status: int, body, content_type, extra_headers=None) -> int:
        """Write the status, headers and body of one response and return the status."""
        # Recorded first, so the framework's log hook sees the status.
        self._sent_status = status
        try:
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            # A HEAD response keeps the headers and carries no body.
            if body and self.command != "HEAD":
                self.wfile.write(body)
        except OSError:  # the client went away; nothing left to tell it
            self.close_connection = True
        return status

    def _send_json(self, status: int, payload, extra_headers=None) -> int:
        """Serialise one JSON body; a 204 carries no body, length or content type."""
        if status == 204:
            return self._write(status, None, None, extra_headers)
        return self._write(status, json.dumps(payload).encode("utf-8"), JSON_TYPE,
                           extra_headers)

    def _send_text(self, status: int, text: str, content_type: str) -> int:
        """Write one text body with an explicit content type."""
        return self._write(status, text.encode("utf-8"), content_type)

    def _fail(self, status: int, code: str, message: str, fields=None,
              extra_headers=None) -> int:
        """Build the one error envelope and write it; the only builder there is."""
        error = {"code": code, "message": message}
        if fields is not None:
            error["fields"] = fields
        return self._send_json(status, {"error": error}, extra_headers)


class LoopbackServer(ThreadingHTTPServer):
    """Threaded server whose accept backlog holds a browser's parallel sockets."""
    request_queue_size = 128


def parse_args(argv=None):
    """Parse the two flags that decide where the server binds."""
    parser = argparse.ArgumentParser(description="Local employee register")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv)


def main(argv=None):
    """Reject a host that is not a loopback literal, load the data, then serve."""
    args = parse_args(argv)
    # A literal IPv4 or IPv6 loopback is served; an IPv4-mapped form exits 2 as well.
    try:
        address = ip_address(args.host)
    except ValueError:  # not a literal address, so certainly not loopback
        address = None
    if (address is None or not address.is_loopback
            or getattr(address, "ipv4_mapped", None)):
        _stderr(f"--host must be a loopback address, not {args.host!r}")
        raise SystemExit(2)
    store = EmployeeStore(DEFAULT_DATA_FILE)
    try:
        store.load()
    except StorageError as exc:
        _stderr(str(exc))
        raise SystemExit(1)
    EmployeeHandler.store = store
    if address.version == 6:  # the accepted literal decides the stack to bind
        LoopbackServer.address_family = AF_INET6
    try:
        server = LoopbackServer((args.host, args.port), EmployeeHandler)
    except (OSError, OverflowError) as exc:  # in use, not permitted, bad port
        _stderr(f"cannot listen on {args.host}:{args.port} ({exc})")
        raise SystemExit(1)
    with server:
        host, port = server.server_address[:2]
        host = f"[{host}]" if address.version == 6 else host
        base_url = f"http://{host}:{port}/"
        print(f"Employee register serving at {base_url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            _stderr("Employee register stopped")


if __name__ == "__main__":
    main()
