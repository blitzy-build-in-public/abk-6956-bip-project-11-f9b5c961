# Employee register

A single-user employee register for one machine: a Python 3.10+ process, standard library only, serving
a single-page browser interface and a JSON HTTP API on loopback port 8000, keeping records in one local
JSON file. It needs a current browser with `fetch` and `<dialog>`; older ones are not supported.

## Run

```bash
python3 app.py
```

Then open http://127.0.0.1:8000. Optional flags: `--host` (default `127.0.0.1`, a literal loopback IP
only, so `localhost` is refused with exit code 2) and `--port` (default `8000`). Nothing to install,
build or configure.

`data/employees.json`, beside `app.py` and resolved from the script's directory: created on first start
as `{"schema_version": 1, "next_id": 1, "employees": []}`, it is the only durable copy, and every write
replaces it atomically via a sibling temporary file, so no half-written file exists. Unreadable,
non-JSON, a missing key or another `schema_version`: one stderr line names the file and the fault, exit
code 1, the file untouched — it never starts empty over a file it could not read.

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
`GET /api/employees` accepts `search` (≤ 100 characters), `department`, `status` (`active`/`inactive`),
`sort` (`id`, `first_name`, `last_name`, `employee_code`, `email`, `department`, `job_title`,
`salary_cents`, `hire_date`, `status`, `created_at`, `updated_at`) and `order` (`asc`/`desc`); a longer
`search` or any other value is `400 invalid_parameter`.

Every record carries twelve keys in this order: `id`; `employee_code`, `first_name`, `last_name`,
`email`, `department`, `job_title`; `salary_cents` (minor units, so `123456` is 1234.56); `hire_date`;
`status`; `created_at` and `updated_at` (ISO-8601 UTC, whole seconds, trailing `Z`).

## Errors and validation

Every API failure uses one envelope, `{"error": {"code": ..., "message": ...}}`, with an optional
`fields` map of errors, from eleven codes: 400 `invalid_json`, `invalid_field`, `validation_failed`,
`invalid_parameter`, `invalid_id`; 404 `not_found`; 409 `duplicate`; 413 `payload_too_large`; 405
`method_not_allowed` plus an `Allow` header; 500 `storage_error`, `internal_error`. Unknown `/api/*`
paths, and `/assets/<name>` beyond `app.js`/`styles.css`, get JSON `not_found`; else plain-text 404.

`employee_code`: 1-20 of letters, digits, `-`, `_`, uppercased, unique; `first_name`, `last_name`:
1-100, no control characters; `department`: 1-60; `job_title`: 1-80; `email`: a valid address ≤ 254
chars, lowercased, unique; `salary`: 0-10,000,000, ≤ 2 decimals, stored as integer cents; `hire_date`: a
real `YYYY-MM-DD` from 1900-01-01 to today (UTC); `status`: `active` or `inactive`, default `active`. No
authentication: the loopback bind is the access control; single user, local, unpaginated.

Field failures are collected in one pass; a duplicate code or email alone is `409 duplicate` naming the
field, else `400 validation_failed` with the message in `fields`. `id`, `created_at` and `updated_at`
are server-assigned and refused, as is any key outside the nine mutable fields, with `400 invalid_field`
naming it: the body carries those nine, with `salary` not `salary_cents`.
