"""Domain layer: the twelve-field record schema, the rules every create and
update passes through, and the single durable store behind them."""

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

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

SERVER_FIELDS = ("id", "created_at", "updated_at")

SEARCH_FIELDS = ("first_name", "last_name", "employee_code", "email", "department",
                 "job_title")

STRING_FIELDS = tuple(x for x in RECORD_FIELDS if x not in ("id", "salary_cents"))

ERROR_FIELD_ORDER = ("employee_code", "first_name", "last_name", "email", "department",
                     "job_title", "salary", "hire_date", "status")

MSG_CODE_IN_USE = "Employee code is already in use"
MSG_EMAIL_IN_USE = "Email is already in use"
DUPLICATE_MESSAGE = "Employee code or email is already in use"
UNIQUE_MESSAGE_BY_FIELD = {"employee_code": MSG_CODE_IN_USE,
                           "email": MSG_EMAIL_IN_USE}
UNIQUE_MESSAGES = tuple(UNIQUE_MESSAGE_BY_FIELD[name] for name in UNIQUE_FIELDS)
MSG_CODE_CHARS = "Employee code may contain only letters, digits, hyphen and underscore"
MSG_SALARY_REQUIRED = "Salary is required"
MSG_SALARY_FORMAT = "Salary must be an amount with at most two decimals"
MSG_SALARY_RANGE = "Salary must be between 0 and 10,000,000"

CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SALARY_RE = re.compile(r"^[0-9]{1,8}(\.[0-9]{1,2})?$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
STAMP_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")

CODE_MAX = 20
NAME_MAX = 100
EMAIL_MAX = 254
DEPARTMENT_MAX = 60
JOB_TITLE_MAX = 80
SALARY_MAX_CENTS = 1_000_000_000
HIRE_DATE_MIN = "1900-01-01"

# Loaded text fields: maximum length, pattern, and whether control chars are banned.
LOADED_TEXT_RULES = (("employee_code", CODE_MAX, CODE_RE, False),
                     ("first_name", NAME_MAX, None, True),
                     ("last_name", NAME_MAX, None, True),
                     ("email", EMAIL_MAX, EMAIL_RE, False),
                     ("department", DEPARTMENT_MAX, None, False),
                     ("job_title", JOB_TITLE_MAX, None, False))

SCHEMA_VERSION = 1
DEFAULT_DATA_FILE = Path(__file__).resolve().parent / "data" / "employees.json"


class DomainError(Exception):
    """Base class for the store failures the transport maps to an envelope."""


class NotFound(DomainError):
    """No record exists for the requested id."""


class Duplicate(DomainError):
    """A unique field is already taken by another record."""

    def __init__(self, fields: dict) -> None:
        """Carry the per-field in-use messages alongside the top-level one."""
        super().__init__(DUPLICATE_MESSAGE)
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
    """Parse a decimal string to integer cents, ASCII digits only, rounding a third
    decimal half up by comparing digit characters rather than doing float maths."""
    sign = -1 if text.startswith("-") else 1
    whole, _, fraction = (text[1:] if sign < 0 else text).partition(".")
    whole_digits = whole.isascii() and whole.isdigit()
    fraction_digits = fraction.isascii() and fraction.isdigit()
    if not whole_digits or (fraction and not fraction_digits):
        raise ValueError(MSG_SALARY_FORMAT)
    cents = int(whole) * 100 + int(fraction[:2].ljust(2, "0"))
    if len(fraction) > 2 and fraction[2] >= "5":
        cents += 1
    return sign * cents


def _parse_salary(value) -> int:
    """Return integer cents for a major-unit salary; ValueError carries the message.
    An int scales by 100, a float parses repr's digits, a str must match SALARY_RE."""
    if isinstance(value, bool):
        raise ValueError(MSG_SALARY_FORMAT)
    if isinstance(value, int):
        cents = value * 100
    elif isinstance(value, float):
        if not 0 <= value <= SALARY_MAX_CENTS // 100:
            raise ValueError(MSG_SALARY_RANGE)
        cents = _cents_from_decimal(repr(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(MSG_SALARY_REQUIRED)
        if not SALARY_RE.fullmatch(text):
            raise ValueError(MSG_SALARY_FORMAT)
        cents = _cents_from_decimal(text)
    else:
        raise ValueError(MSG_SALARY_FORMAT)
    if not 0 <= cents <= SALARY_MAX_CENTS:
        raise ValueError(MSG_SALARY_RANGE)
    return cents


def _text_value(payload, name, label, max_length, errors,
                normalizer=None) -> str | None:
    """Return a required text field trimmed, normalized and length-checked."""
    raw = payload.get(name)
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        errors[name] = f"{label} is required"
        return None
    if normalizer is not None:
        value = normalizer(value)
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
    """Return the effective status: an absent key keeps the stored one, else active.
    A present value must be exactly ``active`` or ``inactive``, a ``null`` included."""
    if "status" not in payload:
        return current_record["status"] if current_record is not None else "active"
    value = payload["status"]
    if isinstance(value, str):
        value = value.strip()
    if value not in STATUS_VALUES:
        errors["status"] = "Status must be active or inactive"
        return None
    return value


def _check_unique(code, email, existing_records, current_record, errors) -> None:
    """Record uniqueness failures last, casefolded, excluding the record itself."""
    current_id = current_record["id"] if current_record is not None else None
    values = {"employee_code": code, "email": email}
    for record in existing_records:
        if record["id"] == current_id:
            continue
        for name in UNIQUE_FIELDS:
            value = values[name]
            if value is not None and record[name].casefold() == value.casefold():
                errors[name] = UNIQUE_MESSAGE_BY_FIELD[name]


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
    """Validate one create or update payload and return ``(fields, errors)``.
    Every failure is collected at once; ``current_record`` is excluded."""
    errors: dict[str, str] = {}

    code = _text_value(payload, "employee_code", "Employee code", CODE_MAX, errors,
                       str.upper)
    if code is not None and not CODE_RE.fullmatch(code):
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

    email = _text_value(payload, "email", "Email", EMAIL_MAX, errors, str.lower)
    if email is not None and not EMAIL_RE.fullmatch(email):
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


def _matches(record: dict, needle, department, status) -> bool:
    """Apply the list filters; ``needle`` and ``department`` arrive casefolded."""
    if status is not None and record["status"] != status:
        return False
    if department is not None and record["department"].casefold() != department:
        return False
    if needle is not None:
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


def _loaded_record_fault(record: dict) -> str | None:
    """Return the first record field that breaks its rule on load, or None."""
    for name, limit, pattern, control_free in LOADED_TEXT_RULES:
        value = record[name]
        if not value or len(value) > limit:
            return name
        if pattern is not None and not pattern.fullmatch(value):
            return name
        if control_free and not _is_control_free(value):
            return name
    hire_date = record["hire_date"]
    if not (DATE_RE.fullmatch(hire_date) and _is_real_date(hire_date)
            and HIRE_DATE_MIN <= hire_date <= _today_iso()):
        return "hire_date"
    if record["status"] not in STATUS_VALUES:
        return "status"
    if not 0 <= record["salary_cents"] <= SALARY_MAX_CENTS:
        return "salary_cents"
    for name in ("created_at", "updated_at"):
        if not STAMP_RE.fullmatch(record[name]):
            return name
    return None


def _validate_document(document, data_file: Path) -> tuple[dict, int]:
    """Validate a loaded document, returning its records and its next id."""
    if not isinstance(document, dict):
        raise StorageError(f"{data_file}: document must be a JSON object")
    for key in ("schema_version", "next_id", "employees"):
        if key not in document:
            raise StorageError(f"{data_file}: document is missing '{key}'")
    version = document["schema_version"]
    if not _is_positive_int(version) or version != SCHEMA_VERSION:
        raise StorageError(f"{data_file}: unsupported schema_version")
    if not _is_positive_int(document["next_id"]):
        raise StorageError(f"{data_file}: next_id must be a positive integer")
    if not isinstance(document["employees"], list):
        raise StorageError(f"{data_file}: employees must be a list")
    records = {}
    codes, emails = set(), set()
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
        fault = _loaded_record_fault(record)
        if fault is not None:
            raise StorageError(f"{data_file}: record {index} has a bad {fault}")
        for name, seen in (("employee_code", codes), ("email", emails)):
            value = record[name].casefold()
            if value in seen:
                raise StorageError(f"{data_file}: record {index} repeats {name}")
            seen.add(value)
        records[record["id"]] = {name: record[name] for name in RECORD_FIELDS}
    return records, max(document["next_id"], max(records, default=0) + 1)


class EmployeeStore:
    """The single durable owner of employee records over one JSON document.
    The document is written before memory is replaced, inside the one lock."""

    def __init__(self, data_file: Path) -> None:
        """Start empty; the path is the durable document the store persists."""
        self._data_file = Path(data_file)
        self._records: dict[int, dict] = {}
        self._next_id = 1
        self._lock = threading.RLock()

    def load(self) -> None:
        """Create an empty document on first start, else load and validate the file.
        Raises StorageError when the file cannot be read, created or validated."""
        with self._lock:
            if self._data_file.exists():
                self._records, self._next_id = self._read_document()
                return
            try:
                self._data_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                raise StorageError(
                    f"{self._data_file}: cannot be created ({exc})") from exc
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
        except ValueError as exc:
            raise StorageError(
                f"{self._data_file}: is not valid JSON ({exc})") from exc
        return _validate_document(document, self._data_file)

    def _write_document(self, document: dict) -> None:
        """Replace the data file atomically: sibling temp, fsync, then rename.

        Any failure unlinks the temp name and raises StorageError; no sort_keys."""
        tmp = self._data_file.with_name(self._data_file.name + ".tmp")
        try:
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=True, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._data_file)
        except Exception as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise StorageError(f"{self._data_file}: cannot be written ({exc})") from exc

    def list(self, search=None, department=None, status=None, sort="id",
             order="asc") -> dict:
        """Return matching records, the match count and the department set.
        Filters apply in memory, and the records are shallow copies, never shared."""
        with self._lock:
            departments = sorted({r["department"] for r in self._records.values()})
            # Fold the request's values once per call, not once per record.
            needle = search.casefold() if search else None
            folded_department = (department.casefold()
                                 if department is not None else None)
            matches = [record for record in self._records.values()
                       if _matches(record, needle, folded_department, status)]
            matches.sort(key=lambda record: _sort_key(record, sort),
                         reverse=(order == "desc"))
            return {"employees": [dict(record) for record in matches],
                    "total": len(matches), "departments": departments}

    def get(self, employee_id: int) -> dict:
        """Return a copy of the record for ``employee_id``; NotFound when absent."""
        with self._lock:
            record = self._records.get(employee_id)
            if record is None:
                raise NotFound(f"No employee with id {employee_id}")
            return dict(record)

    def _raise_if_taken(self, fields: dict, current_id) -> None:
        """Re-check uniqueness under the lock: two threads can pass validation."""
        taken = {}
        for record in self._records.values():
            if record["id"] == current_id:
                continue
            for name in UNIQUE_FIELDS:
                if record[name].casefold() == fields[name].casefold():
                    taken[name] = UNIQUE_MESSAGE_BY_FIELD[name]
        if taken:
            raise Duplicate(taken)

    def create(self, fields: dict) -> dict:
        """Persist a new record and return a copy; raises Duplicate or StorageError."""
        with self._lock:
            self._raise_if_taken(fields, None)
            new_id = self._next_id
            now = _now_iso()
            records = dict(self._records)
            records[new_id] = _build_record(new_id, fields, now, now)
            self._write_document(_build_document(records, new_id + 1))
            self._records = records
            self._next_id = new_id + 1
            return dict(records[new_id])

    def update(self, employee_id: int, fields: dict) -> dict:
        """Replace every mutable field of a record, persist it and return a copy.
        Raises NotFound, Duplicate or StorageError; id and created_at are kept."""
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
            return dict(records[employee_id])

    def delete(self, employee_id: int) -> None:
        """Remove a record and persist it; raises NotFound or StorageError."""
        with self._lock:
            if employee_id not in self._records:
                raise NotFound(f"No employee with id {employee_id}")
            records = dict(self._records)
            del records[employee_id]
            self._write_document(_build_document(records, self._next_id))
            self._records = records
