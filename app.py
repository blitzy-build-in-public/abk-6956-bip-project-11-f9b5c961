"""Transport tier: the HTTP surface of the local employee register.

Serves the interface and the JSON API on a loopback address, mapping each request
to one route handler and one store call; every failure goes through _fail below.
"""

import argparse
import json
import os
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from employees import (
    DEFAULT_DATA_FILE, Duplicate, EmployeeStore, MUTABLE_FIELDS, NotFound,
    SORT_FIELDS, STATUS_VALUES, StorageError, UNIQUE_MESSAGES, normalize_and_validate)

# The web assets and the data file resolve from this module's own directory, so the
# product serves the same files whatever the working directory happens to be.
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
ORDER_VALUES = ("asc", "desc")

JSON_TYPE = "application/json; charset=utf-8"
TEXT_TYPE = "text/plain; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"
DUPLICATE_MESSAGE = "Employee code or email is already in use"

# (path pattern, {method: handler name}); a trailing slash matches no route.
ROUTES = (
    (re.compile(r"^/$"), {"GET": "_index"}),
    (re.compile(r"^/api/employees$"), {"GET": "_list", "POST": "_create"}),
    (re.compile(r"^/api/employees/([^/]+)$"),
     {"GET": "_get", "PUT": "_update", "DELETE": "_delete"}),
    (re.compile(r"^/assets/([^/]+)$"), {"GET": "_asset"}),
)


def _stderr(message: str) -> None:
    """Write one diagnostic line to file descriptor 2."""
    os.write(2, f"app.py: {message}\n".encode("utf-8"))


class EmployeeHandler(BaseHTTPRequestHandler):
    """Frames each request, dispatches it, and writes exactly one response."""

    # Assigned once at startup and shared by every handler thread.
    store = None

    # Set by _write; framing failures answer themselves, so handlers read it back.
    _sent_status = None

    def do_GET(self):
        return self._dispatch("GET")

    def do_POST(self):
        return self._dispatch("POST")

    def do_PUT(self):
        return self._dispatch("PUT")

    def do_DELETE(self):
        return self._dispatch("DELETE")

    def __getattr__(self, name):
        # Undeclared verbs (HEAD, PATCH, OPTIONS, ...) reach the route table here,
        # so a known path answers 405 with its Allow list instead of a 501.
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def _method_not_allowed(self):
        """Dispatch an undeclared verb; the route table decides 405 or 404."""
        return self._dispatch(self.command)

    def log_message(self, format, *args):
        """Stay silent: _dispatch prints the one line per request we keep."""

    def _dispatch(self, method: str):
        """Handle one request, write one response and log one line for it."""
        started = datetime.now()
        parts = urlsplit(self.path)
        self._sent_status = None
        status = None
        try:
            query = parse_qs(parts.query, keep_blank_values=True)
            status = self._route(method, parts.path, query)
        except NotFound:
            status = self._fail(404, "not_found", "Not found")
        except Duplicate as exc:
            status = self._fail(409, "duplicate", DUPLICATE_MESSAGE, exc.fields)
        except StorageError:
            status = self._fail(500, "storage_error",
                                "The data file could not be written")
        except Exception as exc:  # no traceback ever reaches the client
            _stderr(f"{exc.__class__.__name__}: {exc}")
            status = self._fail(500, "internal_error", "An unexpected error occurred")
        finally:
            elapsed = (datetime.now() - started).total_seconds() * 1000.0
            print(f"{self.command} {parts.path} {status} {elapsed:.1f}ms")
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
            if name == "_list":
                return self._list(query)
            return getattr(self, name)(*match.groups())
        if path.startswith("/api/"):
            return self._fail(404, "not_found", "Not found")
        return self._send_text(404, "Not found", TEXT_TYPE)

    def _index(self):
        """Serve the single-page shell."""
        try:
            text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        except OSError:
            return self._fail(404, "not_found", "Not found")
        return self._send_text(200, text, HTML_TYPE)

    def _asset(self, name: str):
        """Serve one of the two registered assets; any other name is a JSON 404."""
        entry = ASSETS.get(name)
        if entry is None:
            return self._fail(404, "not_found", "Not found")
        try:
            text = (WEB_DIR / entry[0]).read_text(encoding="utf-8")
        except OSError:
            return self._fail(404, "not_found", "Not found")
        return self._send_text(200, text, entry[1])

    def _list(self, query: dict):
        """Answer the filtered, sorted collection, validating the query first."""
        # First of a repeated parameter wins; a blank search or department is unset.
        search = (query.get("search") or [""])[0]
        department = (query.get("department") or [""])[0]
        status = (query.get("status") or [""])[0]
        sort = (query.get("sort") or ["id"])[0]
        order = (query.get("order") or ["asc"])[0]
        if (len(search) > SEARCH_MAX or sort not in SORT_FIELDS
                or order not in ORDER_VALUES
                or ("status" in query and status not in STATUS_VALUES)):
            return self._fail(400, "invalid_parameter", "Invalid query parameter")
        return self._send_json(200, self.store.list(
            search=search or None, department=department or None,
            status=status or None, sort=sort, order=order))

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
        value = int(id_text) if id_text.isascii() and id_text.isdigit() else 0
        if value > 0:
            return value
        self._fail(400, "invalid_id", "Employee id must be a positive integer")
        return None

    def _read_json_body(self):
        """Return the parsed request object, or None once the failure is written."""
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()):
            # A chunked, missing, repeated or non-numeric length is never read.
            return self._invalid_body()
        declared = int(lengths[0])
        if declared > MAX_BODY:
            self._discard(declared)
            self.close_connection = True  # the response says close, so close.
            self._fail(413, "payload_too_large", "Request body is too large",
                       extra_headers={"Connection": "close"})
            return None
        raw = self.rfile.read(declared)
        if len(raw) != declared:
            return self._invalid_body()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:  # not UTF-8, or not JSON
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
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except OSError:  # the client went away; nothing left to tell it
                pass
        self._sent_status = status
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


def parse_args(argv=None):
    """Parse the two flags that decide where the server binds."""
    parser = argparse.ArgumentParser(description="Local employee register")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    return parser.parse_args(argv)


def main(argv=None):
    """Reject a non-loopback host, load the data file, then serve until stopped."""
    args = parse_args(argv)
    try:
        loopback = ip_address(args.host).is_loopback
    except ValueError:  # not a literal address, so certainly not loopback
        loopback = False
    if not loopback:
        _stderr("--host must be a loopback IP address")
        raise SystemExit(2)
    store = EmployeeStore(DEFAULT_DATA_FILE)
    try:
        store.load()
    except StorageError as exc:
        _stderr(str(exc))
        raise SystemExit(1)
    EmployeeHandler.store = store
    with ThreadingHTTPServer((args.host, args.port), EmployeeHandler) as server:
        print(f"Employee register serving at http://{args.host}:{args.port}/")
        server.serve_forever()


if __name__ == "__main__":
    main()
