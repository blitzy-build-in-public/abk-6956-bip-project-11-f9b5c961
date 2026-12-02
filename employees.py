"""Domain layer for the employee register: schema, validation, persistence.

Holds the twelve-field record schema, the rules every create and update passes
through, and the single durable store: one JSON document loaded into an
insertion-ordered dict and replaced atomically on every mutation.
"""

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

# Record fields in serialization order; this tuple is the document's key order.
RECORD_FIELDS = ("id", "employee_code", "first_name", "last_name", "email",
                 "department", "job_title", "salary_cents", "hire_date", "status",
                 "created_at", "updated_at")

# Request fields a client may send; `salary` is major units, the record holds cents.
MUTABLE_FIELDS = ("employee_code", "first_name", "last_name", "email", "department",
                  "job_title", "salary", "hire_date", "status")

STATUS_VALUES = ("active", "inactive")

SORT_FIELDS = ("id", "first_name", "last_name", "employee_code", "email", "department",
               "job_title", "salary_cents", "hire_date", "status", "created_at",
               "updated_at")

UNIQUE_FIELDS = ("employee_code", "email")

# Keys the server assigns; a client that sends one is told, never ignored.
SERVER_FIELDS = ("id", "created_at", "updated_at")

SEARCH_FIELDS = ("first_name", "last_name", "employee_code", "email", "department",
                 "job_title")

STRING_FIELDS = tuple(x for x in RECORD_FIELDS if x not in ("id", "salary_cents"))

# Order in which failures are reported; server-owned and unknown keys follow.
ERROR_FIELD_ORDER = ("employee_code", "first_name", "last_name", "email", "department",
                     "job_title", "salary", "hire_date", "status")

MSG_CODE_IN_USE = "Employee code is already in use"
MSG_EMAIL_IN_USE = "Email is already in use"
UNIQUE_MESSAGES = (MSG_CODE_IN_USE, MSG_EMAIL_IN_USE)
MSG_CODE_CHARS = "Employee code may contain only letters, digits, hyphen and underscore"
MSG_SALARY_REQUIRED = "Salary is required"
MSG_SALARY_FORMAT = "Salary must be an amount with at most two decimals"
MSG_SALARY_RANGE = "Salary must be between 0 and 10,000,000"

CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SALARY_RE = re.compile(r"^\d{1,8}(\.\d{1,2})?$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CODE_MAX = 20
NAME_MAX = 100
EMAIL_MAX = 254
DEPARTMENT_MAX = 60
JOB_TITLE_MAX = 80
SALARY_MAX_CENTS = 1_000_000_000
HIRE_DATE_MIN = "1900-01-01"

SCHEMA_VERSION = 1
DEFAULT_DATA_FILE = Path(__file__).resolve().parent / "data" / "employees.json"


class DomainError(Exception):
    """Base class for the store failures the transport maps to an envelope."""


class NotFound(DomainError):
    """No record exists for the requested id."""


class Duplicate(DomainError):
    """A unique field is already taken by another record."""

    def __init__(self, fields: dict) -> None:
        super().__init__("Employee code or email is already in use")
        self.fields = fields


class StorageError(DomainError):
    """The data file could not be read, or could not be written."""


def _now_iso() -> str:
    """Return the current UTC time, ISO-8601, whole seconds, trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_iso() -> str:
    """Return the current UTC date as YYYY-MM-DD, the hire_date ceiling."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _is_control_free(value: str) -> bool:
    """Return True when the string holds no C0 control character and no DEL."""
    return not any(ord(char) < 32 or ord(char) == 127 for char in value)


def _is_real_date(value: str) -> bool:
    """Return True when a YYYY-MM-DD string names a real calendar date."""
    year, month, day = (int(part) for part in value.split("-"))
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return True


def _is_positive_int(value) -> bool:
    """Return True for an int, a bool excluded, greater than zero."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _cents_from_decimal(text: str) -> int:
    """Parse a decimal string into integer cents, rounding a third digit half up.

    Only a float's shortest round-trip form reaches the third decimal; it is rounded
    by comparing digit characters, so no float or round() ever touches money.
    """
    sign = -1 if text.startswith("-") else 1
    whole, _, fraction = (text[1:] if sign < 0 else text).partition(".")
    if not whole.isdigit() or (fraction and not fraction.isdigit()):
        raise ValueError(MSG_SALARY_FORMAT)
    cents = int(whole) * 100 + int(fraction[:2].ljust(2, "0"))
    if len(fraction) > 2 and fraction[2] >= "5":
        cents += 1
    return sign * cents


def _parse_salary(value) -> int:
    """Return integer cents for a major-unit salary; ValueError if invalid.

    A JSON number is reduced to its shortest round-trip decimal string before parsing,
    so no float arithmetic is applied to money; a bool is rejected, because True is an
    int. Outside 0-10,000,000 major units raises the range message.
    """
    if isinstance(value, bool):
        raise ValueError(MSG_SALARY_FORMAT)
    if isinstance(value, int):
        cents = value * 100
    elif isinstance(value, float):
        cents = _cents_from_decimal(repr(value))
    elif isinstance(value, str) and SALARY_RE.fullmatch(value):
        cents = _cents_from_decimal(value)
    else:
        raise ValueError(MSG_SALARY_FORMAT)
    if not 0 <= cents <= SALARY_MAX_CENTS:
        raise ValueError(MSG_SALARY_RANGE)
    return cents


def _text_value(payload, name, label, max_length, errors) -> str | None:
    """Return the trimmed value of a required text field, recording its failure."""
    raw = payload.get(name)
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        errors[name] = f"{label} is required"
        return None
    if len(value) > max_length:
        errors[name] = f"{label} must be at most {max_length} characters"
        return None
    return value


def _hire_date_value(payload, errors) -> str | None:
    """Return the normalized hire_date; lexicographic order is chronological."""
    raw = payload.get("hire_date")
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        errors["hire_date"] = "Hire date is required"
    elif not DATE_RE.fullmatch(value):
        errors["hire_date"] = "Hire date must be a date in YYYY-MM-DD form"
    elif not _is_real_date(value):
        errors["hire_date"] = "Hire date must be a real date"
    elif value < HIRE_DATE_MIN:
        errors["hire_date"] = "Hire date must not be before 1900-01-01"
    elif value > _today_iso():
        errors["hire_date"] = "Hire date must not be in the future"
    else:
        return value
    return None


def _resolve_status(payload, current_record, errors) -> str | None:
    """Return the effective status: sent value, else the stored one, else active."""
    value = payload.get("status")
    if value is None:
        return current_record["status"] if current_record is not None else "active"
    if value not in STATUS_VALUES:
        errors["status"] = "Status must be active or inactive"
        return None
    return value


def _check_unique(code, email, existing_records, current_record, errors) -> None:
    """Record uniqueness failures last, casefolded, excluding the record itself."""
    current_id = current_record["id"] if current_record is not None else None
    for record in existing_records:
        if record["id"] == current_id:
            continue
        if code is not None and record["employee_code"].casefold() == code.casefold():
            errors["employee_code"] = MSG_CODE_IN_USE
        if email is not None and record["email"].casefold() == email.casefold():
            errors["email"] = MSG_EMAIL_IN_USE


def _check_unknown_keys(payload, errors) -> None:
    """Reject server-owned and unrecognised body keys by name."""
    for key in payload:
        if key in MUTABLE_FIELDS:
            continue
        if key in SERVER_FIELDS:
            errors[key] = f"{key} is assigned by the server"
        else:
            errors[key] = f"{key} is not a recognised field"


def normalize_and_validate(payload: dict, existing_records, current_record):
    """Validate one create or update payload, collecting every failure at once.

    Returns ``(fields, errors)`` with exactly one of the two populated: ``fields``
    holds the normalized mutable values with ``salary_cents`` in place of ``salary``,
    and ``errors`` maps every failing field, not only the first, to its message in
    record field order. Pure: nothing is mutated and no file is opened.
    ``current_record`` is the record under update, or None when creating, and is
    excluded from its own uniqueness comparison.
    """
    errors: dict[str, str] = {}

    code = _text_value(payload, "employee_code", "Employee code", CODE_MAX, errors)
    if code is not None:
        code = code.upper()
        if not CODE_RE.fullmatch(code):
            errors["employee_code"] = MSG_CODE_CHARS
            code = None

    first_name = _text_value(payload, "first_name", "First name", NAME_MAX, errors)
    if first_name is not None and not _is_control_free(first_name):
        errors["first_name"] = "First name must not contain control characters"
        first_name = None

    last_name = _text_value(payload, "last_name", "Last name", NAME_MAX, errors)
    if last_name is not None and not _is_control_free(last_name):
        errors["last_name"] = "Last name must not contain control characters"
        last_name = None

    email = _text_value(payload, "email", "Email", EMAIL_MAX, errors)
    if email is not None:
        email = email.lower()
        if not EMAIL_RE.fullmatch(email):
            errors["email"] = "Email must be a valid address"
            email = None

    department = _text_value(payload, "department", "Department", DEPARTMENT_MAX,
                             errors)
    job_title = _text_value(payload, "job_title", "Job title", JOB_TITLE_MAX, errors)

    salary_cents = None
    if payload.get("salary") is None:
        errors["salary"] = MSG_SALARY_REQUIRED
    else:
        try:
            salary_cents = _parse_salary(payload["salary"])
        except ValueError as exc:
            errors["salary"] = str(exc)

    hire_date = _hire_date_value(payload, errors)
    status = _resolve_status(payload, current_record, errors)

    _check_unique(code, email, existing_records, current_record, errors)
    _check_unknown_keys(payload, errors)

    if errors:
        ordered = {name: errors[name] for name in ERROR_FIELD_ORDER if name in errors}
        ordered.update((k, v) for k, v in errors.items() if k not in ordered)
        return {}, ordered
    return {
        "employee_code": code, "first_name": first_name, "last_name": last_name,
        "email": email, "department": department, "job_title": job_title,
        "salary_cents": salary_cents, "hire_date": hire_date, "status": status,
    }, {}


def _matches(record: dict, search, department, status) -> bool:
    """Apply the list filters; comparisons that ignore case are casefolded."""
    if status and record["status"] != status:
        return False
    if department and record["department"].casefold() != department.casefold():
        return False
    if search:
        needle = search.casefold()
        return any(needle in record[name].casefold() for name in SEARCH_FIELDS)
    return True


def _sort_key(record: dict, sort: str) -> tuple:
    """Return the ordering key; ties break by id in the requested direction."""
    if sort == "last_name":
        return (record["last_name"].casefold(), record["first_name"].casefold(),
                record["id"])
    value = record[sort]
    return (value.casefold() if isinstance(value, str) else value, record["id"])


def _build_record(record_id, fields, created_at, updated_at) -> dict:
    """Build a record in RECORD_FIELDS order from validated mutable fields."""
    values = dict(fields, id=record_id, created_at=created_at)
    values["updated_at"] = updated_at
    return {name: values[name] for name in RECORD_FIELDS}


def _build_document(records: dict, next_id: int) -> dict:
    """Build the persisted document: records by id, each keeping field order."""
    employees = [{name: record[name] for name in RECORD_FIELDS}
                 for _, record in sorted(records.items())]
    return {"schema_version": SCHEMA_VERSION, "next_id": next_id,
            "employees": employees}


def _validate_document(document, data_file: Path) -> tuple[dict, int]:
    """Validate a loaded document, returning its records and its next id."""
    if not isinstance(document, dict):
        raise StorageError(f"{data_file}: document must be a JSON object")
    for key in ("schema_version", "next_id", "employees"):
        if key not in document:
            raise StorageError(f"{data_file}: document is missing '{key}'")
    if document["schema_version"] != SCHEMA_VERSION:
        raise StorageError(f"{data_file}: unsupported schema_version")
    if not _is_positive_int(document["next_id"]):
        raise StorageError(f"{data_file}: next_id must be a positive integer")
    if not isinstance(document["employees"], list):
        raise StorageError(f"{data_file}: employees must be a list")
    records = {}
    for index, record in enumerate(document["employees"]):
        if not isinstance(record, dict) or set(record) != set(RECORD_FIELDS):
            raise StorageError(f"{data_file}: record {index} is malformed")
        if not _is_positive_int(record["id"]) or record["id"] in records:
            raise StorageError(f"{data_file}: record {index} has a bad id")
        salary_cents = record["salary_cents"]
        if isinstance(salary_cents, bool) or not isinstance(salary_cents, int):
            raise StorageError(f"{data_file}: record {index} has bad salary_cents")
        if not all(isinstance(record[name], str) for name in STRING_FIELDS):
            raise StorageError(f"{data_file}: record {index} has non-text fields")
        records[record["id"]] = record
    return records, max(document["next_id"], max(records, default=0) + 1)


class EmployeeStore:
    """The single durable owner of employee records over one JSON document."""

    def __init__(self, data_file: Path) -> None:
        self._data_file = Path(data_file)
        self._records: dict[int, dict] = {}
        self._next_id = 1
        self._lock = threading.RLock()

    def load(self) -> None:
        """Create an empty document on first start, else load and validate the file."""
        with self._lock:
            if self._data_file.exists():
                self._records, self._next_id = self._read_document()
                return
            self._data_file.parent.mkdir(parents=True, exist_ok=True)
            self._write_document({"schema_version": SCHEMA_VERSION, "next_id": 1,
                                  "employees": []})
            self._records, self._next_id = {}, 1

    def _read_document(self) -> tuple[dict, int]:
        """Read and validate the document; StorageError names the file and fault."""
        try:
            with open(self._data_file, "r", encoding="utf-8") as handle:
                document = json.load(handle)
        except OSError as exc:
            raise StorageError(f"{self._data_file}: cannot be read ({exc})") from exc
        except json.JSONDecodeError as exc:
            raise StorageError(f"{self._data_file}: is not valid JSON") from exc
        return _validate_document(document, self._data_file)

    def _write_document(self, document: dict) -> None:
        """Replace the data file atomically: sibling temp, fsync, then rename.

        The temp file sits beside the data file so the rename never crosses a
        filesystem; insertion order carries the field order, so no sort_keys.
        """
        tmp = self._data_file.with_name(self._data_file.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=True, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._data_file)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise StorageError(f"{self._data_file}: cannot be written ({exc})") from exc

    def list(self, search=None, department=None, status=None, sort="id",
             order="asc") -> dict:
        """Return matching records, the match count and the department set.

        Filters apply to the in-memory dict, so no query opens the data file, and
        ``departments`` covers every record whatever the filters.
        """
        with self._lock:
            departments = sorted({r["department"] for r in self._records.values()})
            matches = [record for record in self._records.values()
                       if _matches(record, search, department, status)]
            matches.sort(key=lambda record: _sort_key(record, sort),
                         reverse=(order == "desc"))
            return {"employees": matches, "total": len(matches),
                    "departments": departments}

    def get(self, employee_id: int) -> dict:
        """Return the record for ``employee_id``; raise NotFound when absent."""
        with self._lock:
            record = self._records.get(employee_id)
            if record is None:
                raise NotFound(f"No employee with id {employee_id}")
            return record

    def _raise_if_taken(self, fields: dict, current_id) -> None:
        """Re-check uniqueness under the lock: two threads can pass validation."""
        taken = {}
        for record in self._records.values():
            if record["id"] == current_id:
                continue
            if record["employee_code"].casefold() == fields["employee_code"].casefold():
                taken["employee_code"] = MSG_CODE_IN_USE
            if record["email"].casefold() == fields["email"].casefold():
                taken["email"] = MSG_EMAIL_IN_USE
        if taken:
            raise Duplicate(taken)

    def create(self, fields: dict) -> dict:
        """Persist one new record and return it; raise Duplicate when taken."""
        with self._lock:
            self._raise_if_taken(fields, None)
            new_id = self._next_id
            now = _now_iso()
            records = dict(self._records)
            records[new_id] = _build_record(new_id, fields, now, now)
            self._write_document(_build_document(records, new_id + 1))
            self._records = records
            self._next_id = new_id + 1
            return records[new_id]

    def update(self, employee_id: int, fields: dict) -> dict:
        """Replace every mutable field of a record and persist it.

        Raises NotFound for an absent id and Duplicate for a taken unique field; id
        and created_at are preserved and updated_at is refreshed.
        """
        with self._lock:
            current = self._records.get(employee_id)
            if current is None:
                raise NotFound(f"No employee with id {employee_id}")
            self._raise_if_taken(fields, employee_id)
            records = dict(self._records)
            records[employee_id] = _build_record(employee_id, fields,
                                                 current["created_at"], _now_iso())
            self._write_document(_build_document(records, self._next_id))
            self._records = records
            return records[employee_id]

    def delete(self, employee_id: int) -> None:
        """Remove a record and persist the removal; raise NotFound when absent."""
        with self._lock:
            if employee_id not in self._records:
                raise NotFound(f"No employee with id {employee_id}")
            records = dict(self._records)
            del records[employee_id]
            self._write_document(_build_document(records, self._next_id))
            self._records = records
