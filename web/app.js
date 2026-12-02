// The browser client: one state object, one render path and one API call site.
(() => {
  "use strict";

  const API_EMPLOYEES = "/api/employees";
  const recordPath = (id) => `${API_EMPLOYEES}/${id}`;
  const SEARCH_DEBOUNCE_MS = 250;
  const TOAST_LIFETIME_MS = 4000;
  const TOAST_LIMIT = 3;
  const NOT_FOUND_MESSAGE = "This employee no longer exists";

  // The nine request fields in record order; id and the timestamps stay server-owned.
  const EDITOR_FIELDS = ["employee_code", "first_name", "last_name", "email",
    "department", "job_title", "salary", "hire_date", "status"];

  const REQUIRED_MESSAGES = {
    employee_code: "Employee code is required", first_name: "First name is required",
    last_name: "Last name is required", email: "Email is required",
    department: "Department is required", job_title: "Job title is required",
    salary: "Salary is required", hire_date: "Hire date is required",
  };

  const STATUS_LABELS = { active: "Active", inactive: "Inactive" };  // what both selects label these two values

  // The twelve record fields in serialization order, labelled for the detail panel.
  const DETAIL_FIELDS = [
    ["id", "Id"], ["employee_code", "Employee code"], ["first_name", "First name"],
    ["last_name", "Last name"], ["email", "Email"], ["department", "Department"],
    ["job_title", "Job title"], ["salary_cents", "Salary"], ["hire_date", "Hire date"],
    ["status", "Status"], ["created_at", "Created at"], ["updated_at", "Updated at"],
  ];

  const state = {
    employees: [], departments: [], total: 0,
    filters: { search: "", department: "", status: "" },
    sort: "id", order: "asc",
    selectedId: null, editingId: null, form: null, pendingDelete: null,
    loading: false, bannerError: null, formError: null,
  };

  let loadSequence = 0;  // only the newest list request may paint; a stale answer is dropped

  const runSearch = debounce(() => {  // held so a toolbar reset can cancel a scheduled search
    state.filters.search = byId("search").value.trim();
    load();
  }, SEARCH_DEBOUNCE_MS);

  let departmentSignature = null;
  let renderedEmployees = null;  // the row set on screen; an unchanged set is never rebuilt
  let revealDetail = false;

  let requestsInFlight = 0;  // a counter, not a flag: busy stays until the last call settles

  let editorSaveToken = 0;  // a late save answer must not move a dialog a newer save owns

  function setBusy(delta) {
    requestsInFlight += delta;
    state.loading = requestsInFlight > 0;
  }

  const byId = (id) => document.getElementById(id);
  const fieldInput = (name) => byId(`f-${name}`);
  const errorSlot = (name) => byId(`err-${name}`);
  const select = (record) => { revealDetail = byId("detail-panel").hidden; state.selectedId = record.id; render(); };

  function debounce(fn, ms) {
    let timer = null;
    const debounced = (...args) => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        fn(...args);
      }, ms);
    };
    debounced.cancel = () => { clearTimeout(timer); timer = null; };
    debounced.pending = () => timer !== null;  // a keystroke holds text newer than state
    return debounced;
  }

  function text(value) {
    return value === null || value === undefined ? "" : String(value);  // never "null"/"undefined"
  }

  function messageOf(error) {
    return error && error.message ? error.message : "An unexpected error occurred";
  }

  /** The one HTTP call site: JSON in, JSON out; failures throw {code, message, fields}. */
  async function api(method, path, body) {
    const options = { method };
    if (body !== undefined) {
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch (error) {
      throw { code: "network_error", message: "The server could not be reached", fields: null };
    }
    if (response.status === 204) {
      return null;
    }
    const payload = await response.json().catch(() => null);
    if (response.ok && payload !== null) {
      return payload;
    }
    const envelope = payload && payload.error ? payload.error : null;
    if (envelope && typeof envelope.code === "string" && typeof envelope.message === "string") {
      throw { code: envelope.code, message: envelope.message, fields: envelope.fields || null };
    }
    throw { code: "internal_error", message: "An unexpected error occurred", fields: null };
  }

  function buildQuery() {
    const params = new URLSearchParams();
    if (state.filters.search) params.set("search", state.filters.search);
    if (state.filters.department) params.set("department", state.filters.department);
    if (state.filters.status) params.set("status", state.filters.status);
    params.set("sort", state.sort);
    params.set("order", state.order);
    return params.toString();
  }

  async function load() {
    loadSequence += 1;
    const sequence = loadSequence;
    const query = buildQuery();
    setBusy(1);
    render();
    try {
      const data = (await api("GET", `${API_EMPLOYEES}?${query}`)) || {};
      if (sequence !== loadSequence || query !== buildQuery()) return;  // a stale answer is dropped
      state.employees = Array.isArray(data.employees) ? data.employees : [];
      state.departments = Array.isArray(data.departments) ? data.departments : [];
      state.total = typeof data.total === "number" ? data.total : state.employees.length;
      // A filter with no record left resets here; a fresh query replaces this answer.
      if (state.filters.department && !state.departments.includes(state.filters.department)) {
        state.filters.department = "";
        load();
        return;
      }
      // Only a banner a failed load raised is cleared; a not-found notice outlives it.
      if (state.bannerError && state.bannerError.fromLoad) state.bannerError = null;
    } catch (error) {
      if (sequence !== loadSequence) return;
      state.bannerError = { message: messageOf(error), fromLoad: true };
    } finally {
      setBusy(-1);
      render();  // on every settle, so a dropped answer cannot leave the busy chrome stuck
    }
  }

  function majorParts(cents) {  // money is integer minor units: cents become digit strings
    const value = Number.isInteger(cents) ? cents : 0;
    const digits = String(Math.abs(value)).padStart(3, "0");
    return { sign: value < 0 ? "-" : "", whole: digits.slice(0, -2), fraction: digits.slice(-2) };
  }

  /** Display only: grouped thousands and two decimals, never sent to the API. */
  function formatMoney(cents) {
    const parts = majorParts(cents);
    let grouped = "";
    for (let index = 0; index < parts.whole.length; index += 1) {
      grouped += parts.whole[index];
      const remaining = parts.whole.length - index - 1;
      if (remaining > 0 && remaining % 3 === 0) grouped += ",";
    }
    return `${parts.sign}${grouped}.${parts.fraction}`;
  }

  /** The salary input's value and the request field: the same cents, no separators. */
  function centsToMajor(cents) {
    const parts = majorParts(cents);
    return `${parts.sign}${parts.whole}.${parts.fraction}`;
  }

  function render() {
    byId("add-employee").disabled = state.loading;
    byId("busy").hidden = !state.loading;
    byId("employee-rows").setAttribute("aria-busy", String(state.loading));
    renderFilters();
    renderTable();
    renderDetail();
    renderBanner();
  }

  function renderFilters() {
    const stale = Boolean(state.bannerError && state.bannerError.fromLoad);  // kept rows are stale
    byId("record-count").textContent =
      `${state.total} ${state.total === 1 ? "employee" : "employees"}${stale ? " (not current)" : ""}`;
    const department = byId("department-filter");
    const signature = JSON.stringify(state.departments);  // one option list per set, not per render
    if (signature !== departmentSignature) {
      departmentSignature = signature;
      const options = [newOption("", "All departments")];
      state.departments.forEach((name) => options.push(newOption(name, name)));
      department.replaceChildren(...options);
    }
    department.value = state.filters.department;
    const search = byId("search");
    if (!runSearch.pending()) search.value = state.filters.search;  // never mid-debounce
    byId("status-filter").value = state.filters.status;
    byId("sort-field").value = state.sort;
    const ascending = state.order === "asc";
    byId("sort-order").textContent = ascending ? "Ascending" : "Descending";
    byId("sort-order").setAttribute("aria-label",
      `Sort direction: ${ascending ? "ascending" : "descending"}`);
  }

  function newOption(value, label) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    return option;
  }

  function cell(value) {
    const node = document.createElement("td");
    node.textContent = value;
    return node;
  }

  function actionButton(label, onClick, ariaLabel) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (ariaLabel) button.setAttribute("aria-label", ariaLabel);
    button.addEventListener("click", onClick);
    return button;
  }

  function emptyRow(message, buttonLabel, onClick, primary) {
    const row = document.createElement("tr");
    row.className = "empty-row";
    const node = document.createElement("td");
    node.colSpan = 8;
    const sentence = document.createElement("span");
    sentence.textContent = message;
    const button = actionButton(buttonLabel, onClick);
    if (primary) button.classList.add("primary");
    node.append(sentence, button);
    row.append(node);
    return row;
  }

  function filtersActive() {
    const { search, department, status } = state.filters;
    return Boolean(search || department || status);
  }

  function clearFilters() {
    runSearch.cancel();
    state.filters = { search: "", department: "", status: "" };
    load();
  }

  function recordRow(record) {
    const row = document.createElement("tr");
    row.dataset.id = String(record.id);
    if (record.id === state.selectedId) row.className = "is-selected";
    row.append(
      cell(text(record.employee_code)),
      cell(`${text(record.first_name)} ${text(record.last_name)}`.trim()),
      cell(text(record.department)),
      cell(text(record.job_title)),
      cell(formatMoney(record.salary_cents)),
      cell(text(record.hire_date)),
      cell(STATUS_LABELS[record.status] || text(record.status)),
    );
    const actions = document.createElement("td");
    actions.className = "actions";
    const employeeCode = text(record.employee_code);
    actions.append(
      actionButton("View", (event) => { event.stopPropagation(); select(record); },
        `View ${employeeCode}`),
      actionButton("Edit", (event) => { event.stopPropagation(); openEditor(record); },
        `Edit ${employeeCode}`),
      actionButton("Delete", (event) => { event.stopPropagation(); askDelete(record); },
        `Delete ${employeeCode}`),
    );
    row.append(actions);
    row.addEventListener("click", () => select(record));  // the View button is its keyboard path
    return row;
  }

  function renderTable() {
    const body = byId("employee-rows");
    document.querySelectorAll("#employee-table thead th[aria-sort]").forEach((header) => {
      const button = header.querySelector("button[data-sort]");
      const active = Boolean(button) && button.dataset.sort === state.sort;
      const direction = state.order === "asc" ? "ascending" : "descending";
      header.setAttribute("aria-sort", active ? direction : "none");
    });
    if (state.employees === renderedEmployees) return renderSelection();  // unchanged set: mark only
    renderedEmployees = state.employees;
    const rows = document.createDocumentFragment();  // built offscreen, swapped in once per render
    if (state.employees.length === 0) {
      // A pan left from a populated list would hide the placeholder's only recovery button.
      const wrap = document.querySelector(".table-wrap");
      if (wrap) wrap.scrollLeft = 0;
      rows.append(filtersActive()
        ? emptyRow("No employees match these filters", "Clear filters", clearFilters)
        : emptyRow("No employees yet", "Add your first employee", () => openEditor(null), true));
    } else {
      state.employees.forEach((record) => rows.append(recordRow(record)));
    }
    body.replaceChildren(rows);
  }

  // A selection repaints one class on rows already built; no row is re-derived.
  const renderSelection = () => byId("employee-rows").querySelectorAll("tr[data-id]").forEach(
    (row) => row.classList.toggle("is-selected", Number(row.dataset.id) === state.selectedId));

  function renderDetail() {
    const panel = byId("detail-panel");
    const record = selectedRecord();
    if (!record) {
      panel.hidden = true;
      return;
    }
    const opening = revealDetail;
    revealDetail = false;
    panel.hidden = false;
    const list = byId("detail-body");
    list.replaceChildren();
    DETAIL_FIELDS.forEach(([key, label]) => {
      const term = document.createElement("dt");
      term.textContent = label;
      const value = document.createElement("dd");
      value.textContent = key === "salary_cents" ? formatMoney(record.salary_cents)
        : key === "status" ? STATUS_LABELS[record.status] || text(record.status) : text(record[key]);
      list.append(term, value);
    });
    if (opening) {  // a user's open brings the filled panel into view; a data-driven one must not
      panel.scrollIntoView({ block: "nearest" });
      byId("detail-title").focus({ preventScroll: true });
    }
  }

  function renderBanner() {
    byId("error-banner").hidden = !state.bannerError;
    byId("error-message").textContent = state.bannerError ? state.bannerError.message : "";
  }

  function announce(message) {
    byId("announcer").textContent = message;
  }

  function showToast(message) {
    const toasts = byId("toasts");
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.textContent = message;
    toasts.append(toast);
    while (toasts.children.length > TOAST_LIMIT) {
      toasts.firstElementChild.remove();
    }
    setTimeout(() => toast.remove(), TOAST_LIFETIME_MS);
  }

  function selectedRecord() {
    return state.selectedId === null
      ? null
      : state.employees.find((item) => item.id === state.selectedId) || null;
  }
  function clearFieldErrors() {
    EDITOR_FIELDS.forEach((name) => {
      const slot = errorSlot(name);
      slot.textContent = "";
      slot.hidden = true;
      fieldInput(name).removeAttribute("aria-invalid");
      fieldInput(name).removeAttribute("aria-describedby");
    });
  }
  function showFieldError(name, message) {
    const slot = errorSlot(name);
    const input = fieldInput(name);
    if (!slot || !input) return false;
    slot.textContent = message;
    slot.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-describedby", slot.id);
    return true;
  }
  function renderFormMessage() {
    const message = byId("form-message");
    message.textContent = state.formError || "";
    message.hidden = !state.formError;
  }
  function readForm() {
    const form = {};
    EDITOR_FIELDS.forEach((name) => { form[name] = fieldInput(name).value.trim(); });
    state.form = form;
    return form;
  }
  function openEditor(record) {
    state.editingId = record ? record.id : null;
    state.formError = null;
    byId("edit-dialog-title").textContent = record ? "Edit employee" : "Add employee";
    const form = {};
    // salary and status stay outside the loop: the record carries cents, a create starts active.
    EDITOR_FIELDS.forEach((name) => {
      if (name !== "salary" && name !== "status") form[name] = record ? text(record[name]) : "";
    });
    form.salary = record ? centsToMajor(record.salary_cents) : "";
    form.status = record ? text(record.status) : "active";
    state.form = form;
    EDITOR_FIELDS.forEach((name) => { fieldInput(name).value = state.form[name]; });
    clearFieldErrors();
    renderFormMessage();
    byId("edit-dialog").showModal();
    fieldInput("employee_code").focus();
  }
  async function submitEditor() {
    state.formError = null;
    clearFieldErrors();
    renderFormMessage();
    const form = readForm();
    // Required checks run before any request; every other rule stays on the server.
    const missing = EDITOR_FIELDS.filter((name) => name !== "status" && !form[name]);
    if (missing.length > 0) {
      missing.forEach((name) => showFieldError(name, REQUIRED_MESSAGES[name]));
      state.formError = "Fill in every required field before saving";
      renderFormMessage();
      return;
    }
    const submit = byId("edit-submit");
    const editingId = state.editingId;
    const creating = editingId === null;
    const token = ++editorSaveToken;
    submit.disabled = true;
    setBusy(1);
    render();
    try {
      const saved = creating
        ? await api("POST", API_EMPLOYEES, form)
        : await api("PUT", recordPath(editingId), form);
      const code = text((saved && saved.employee_code) || form.employee_code);
      const settled = `Employee ${code} ${creating ? "created" : "updated"}`;
      if (token === editorSaveToken) byId("edit-dialog").close();  // a newer save owns the dialog
      showToast(settled);
      announce(settled);
      load();
    } catch (error) {
      if (token !== editorSaveToken) {
        state.bannerError = { message: messageOf(error) };  // no form up: the banner carries it
        render();
        return;
      }
      handleEditorFailure(error);
    } finally {
      submit.disabled = false;
      setBusy(-1);
      render();
    }
  }
  function handleEditorFailure(error) {
    const code = error ? error.code : null;  // a mutation failure belongs to the form on screen
    const gone = code === "not_found" || code === "invalid_id";
    const fields = (error && error.fields) || {};
    const unmapped = [];
    Object.keys(fields).forEach((name) => {
      if (!showFieldError(name, fields[name])) unmapped.push(fields[name]);
    });
    const message = gone ? NOT_FOUND_MESSAGE : messageOf(error);
    state.formError = unmapped.length > 0
      ? `${message}. ${unmapped.join(". ")}` : message;
    renderFormMessage();
    if (gone) load();  // the record is gone, so the table must stop showing it
  }
  function askDelete(record) {
    state.pendingDelete = record;
    // Built as one string and assigned as text, so no record value becomes markup.
    byId("delete-dialog-text").textContent = `Delete ${text(record.employee_code)} ` +
      `(${text(record.first_name)} ${text(record.last_name)})? This cannot be undone.`;
    byId("delete-dialog").showModal();
  }
  async function confirmDelete() {
    const record = state.pendingDelete;
    if (!record) return;
    const confirm = byId("delete-confirm");
    confirm.disabled = true;
    setBusy(1);
    render();
    try {
      await api("DELETE", recordPath(record.id));
      byId("delete-dialog").close();
      if (state.selectedId === record.id) state.selectedId = null;
      const done = `Employee ${text(record.employee_code)} deleted`;
      showToast(done);
      announce(done);
      load();
    } catch (error) {
      byId("delete-dialog").close();
      const gone = Boolean(error) && (error.code === "not_found" || error.code === "invalid_id");
      state.bannerError = { message: gone ? NOT_FOUND_MESSAGE : messageOf(error) };
      if (!gone) {
        render();
        return;
      }
      if (state.selectedId === record.id) state.selectedId = null;
      load();
    } finally {
      confirm.disabled = false;
      setBusy(-1);
      render();
    }
  }
  const toggleOrder = () => { state.order = state.order === "asc" ? "desc" : "asc"; };
  function wire() {
    byId("search").addEventListener("input", runSearch);
    const setFilter = (key, id) => byId(id).addEventListener("change", (event) => {
      state.filters[key] = event.target.value;
      load();
    });
    setFilter("department", "department-filter");
    setFilter("status", "status-filter");
    byId("sort-field").addEventListener("change", (event) => {
      state.sort = event.target.value;
      load();
    });
    byId("sort-order").addEventListener("click", () => { toggleOrder(); load(); });
    document.querySelectorAll("#employee-table thead button[data-sort]").forEach((button) => {
      button.addEventListener("click", () => {
        if (state.sort === button.dataset.sort) {
          toggleOrder();
        } else {
          state.sort = button.dataset.sort;
          state.order = "asc";
        }
        load();
      });
    });
    byId("add-employee").addEventListener("click", () => openEditor(null));
    byId("detail-close").addEventListener("click", () => {
      const row = byId("employee-rows").querySelector(`tr[data-id="${state.selectedId}"]`);
      state.selectedId = null;
      render();
      if (row) row.querySelector("button").focus();  // back to the View button that opened the panel
    });
    byId("detail-edit").addEventListener("click", () => {
      const record = selectedRecord();
      if (record) openEditor(record);
    });
    byId("retry").addEventListener("click", () => {
      state.bannerError = null;
      render();
      load();
    });
    byId("edit-form").addEventListener("submit", (event) => {  // never submits natively
      event.preventDefault();
      submitEditor();
    });
    byId("edit-cancel").addEventListener("click", () => byId("edit-dialog").close());
    byId("edit-dialog").addEventListener("close", () => {
      editorSaveToken += 1;
      state.editingId = null;
      state.form = null;
      state.formError = null;
      clearFieldErrors();
      renderFormMessage();
    });
    byId("delete-confirm").addEventListener("click", confirmDelete);
    byId("delete-cancel").addEventListener("click", () => byId("delete-dialog").close());
    byId("delete-dialog").addEventListener("close", () => { state.pendingDelete = null; });
  }

  wire();
  byId("search").value = state.filters.search;
  load();
})();
