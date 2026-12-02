# Employee register

A single-user employee register for one machine: a Python process that serves a single-page browser
interface and a JSON HTTP API on loopback port 8000, and keeps every record in one local JSON file.

## Requirements

Python 3.10 or newer, standard library only: nothing to install. A current browser with `fetch` and the
`<dialog>` element; older browsers are not supported in this version.

## Run

```bash
python3 app.py
```
Then open http://127.0.0.1:8000. The optional flags are `--host` (default `127.0.0.1`, a literal loopback
IP address, so a hostname such as `localhost` is refused with exit code 2) and `--port` (default `8000`).
There is no install step, no build step and no configuration file: that command is the whole setup.

## Where the data lives

`data/employees.json`, beside `app.py`, resolved from the script's own directory so it does not depend on
the shell's working directory. It is created on first start with the empty document
`{"schema_version": 1, "next_id": 1, "employees": []}`. It is the only durable copy of the records, and
every write replaces it atomically through a sibling temporary file, so a half-written file cannot exist.
Copy the file to back it up. If it cannot be read, is not JSON, is missing a key, or carries a
`schema_version` other than `1`, the process prints one line to stderr naming the file and the fault and
exits with code 1, leaving the file untouched: it never starts empty over a file it could not read.

## API

| Method | Path | Success | Returns |
| --- | --- | --- | --- |
| `GET` | `/` | 200 | the page (`text/html; charset=utf-8`) |
| `GET` | `/assets/app.js`, `/assets/styles.css` | 200 | the client script and the stylesheet |
| `GET` | `/api/employees` | 200 | `{"employees": [...], "total": n, "departments": [...]}` |
| `POST` | `/api/employees` | 201 | the created record, with a `Location: /api/employees/{id}` header |
| `GET` | `/api/employees/{id}` | 200 | the record |
| `PUT` | `/api/employees/{id}` | 200 | the updated record; `status` keeps its stored value when omitted |
| `DELETE` | `/api/employees/{id}` | 204 | empty body |
`GET /api/employees` accepts `search`, `department`, `status` (`active` or `inactive`), `sort` (`id`,
`first_name`, `last_name`, `employee_code`, `email`, `department`, `job_title`, `salary_cents`,
`hire_date`, `status`, `created_at`, `updated_at`) and `order` (`asc` or `desc`). `search` is limited to
100 characters; a longer `search`, or a `sort`, `order` or `status` outside the values listed here,
returns `400 invalid_parameter`.

Every record carries the same twelve keys, in this order: `id` (integer); `employee_code`,
`first_name`, `last_name`, `email`, `department` and `job_title` (strings); `salary_cents`, an
integer in minor units, so `123456` is 1234.56; `hire_date` and `status` (strings); and `created_at`
and `updated_at`, ISO-8601 UTC strings to the whole second with a trailing `Z`, such as
`2026-12-02T08:36:04Z`.

## Errors

Every API failure uses one envelope, `{"error": {"code": ..., "message": ...}}`, with an optional `fields`
map naming each invalid field, and one of eleven codes: `invalid_json` 400, `invalid_field` 400,
`validation_failed` 400, `invalid_parameter` 400, `invalid_id` 400, `not_found` 404, `duplicate` 409,
`payload_too_large` 413, `method_not_allowed` 405 (with an `Allow` header), `storage_error` 500,
`internal_error` 500. An unknown `/api/*` path, and a path under `/assets/` that is not one of those two
files, return the JSON `not_found` envelope; any other unknown path returns a plain-text 404.

## Validation

`employee_code`: 1-20 characters of letters, digits, hyphen or underscore, stored uppercased, unique.
`first_name`, `last_name`: 1-100 characters, no control characters. `department`: 1-60 characters.
`job_title`: 1-80 characters. `email`: a valid address of at most 254 characters, lowercased, unique.
`salary`: a non-negative amount up to 10,000,000 with at most two decimals, stored as integer cents.
`hire_date`: a real `YYYY-MM-DD` date from 1900-01-01 to today (UTC); `status`: `active` or `inactive`,
defaulting to `active`.

The server collects every field failure in one pass and returns them together. A duplicate code or email
is answered `409 duplicate` naming the field when uniqueness is the only failure; if any other field also
fails, the answer is `400 validation_failed` and its `fields` map carries the duplicate message alongside
the rest. `id`, `created_at` and `updated_at` are server-assigned and refused if a client sends them, and
any other key outside the nine fields above is refused the same way, with `400 invalid_field` naming the
key: a request body carries only `employee_code`, `first_name`, `last_name`, `email`, `department`,
`job_title`, `salary`, `hire_date` and `status`.

## Not in this version

No authentication (the loopback bind is the access control), no pagination, no import or export beyond
copying the JSON file, no payroll, attendance or reporting: single user, local only.
