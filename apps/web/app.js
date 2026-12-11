import {createComparison} from "./comparison.js";
import {createRuleEditor} from "./rule-editor.js";
import {setupRuleDrafts} from "./rule-drafts.js";
import {renderSettings} from "./run-settings.js";

const form = document.querySelector("form");
const el = id => document.getElementById(id);
const comparison = createComparison(el("comparison"));
const settings = el("run-settings");
const labels = {"report.html": "Download HTML report", "summary.json": "Download portfolio summary", "equity.json": "Download equity curves", "orders.csv": "Download order ledger", "manifest.json": "Download replay manifest", "search.json": "Download search results"};
const pageParams = new URLSearchParams(location.search);
let active = null;
let timer;
let generation = 0;
let selectedRun;
let copySource;
let copiedParams;
const defaultSearch = {space: [], method: {grid: {}}, objective: {metric: "sharpe_ratio", direction: "maximize"}};
el("search-request").value = JSON.stringify(defaultSearch, null, 2);
let cleanDraft;
let optionsReady = false;
let ruleEditor;
let ruleEditorFields;
let ruleDrafts;
let ruleCatalog;
let ruleStrategy;
let ruleValid = false;
let ruleValidation;
let ruleValidationTimer;
const DOCUMENT_STRATEGY = "rule-document";
const editingRuleDocument = () => form.elements.strategy.value === DOCUMENT_STRATEGY;
let working = false;
const formDefaults = new Map();
const POLL_INTERVAL_MS = 1000;

let invalidField;
let previousDescription;

function clearFieldError() {
  if (!invalidField) return;
  invalidField.removeAttribute("aria-invalid");
  if (previousDescription === null) invalidField.removeAttribute("aria-describedby");
  else invalidField.setAttribute("aria-describedby", previousDescription);
  invalidField = null;
  el("error").textContent = "";
}

form.addEventListener("invalid", event => {
  event.preventDefault();
  const field = event.target;
  const firstInvalid = Array.from(form.elements).find(control => control.willValidate && !control.validity.valid);
  if (field !== firstInvalid) return;

  clearFieldError();
  for (let section = field.closest("details"); section; section = section.parentElement.closest("details")) {
    section.open = true;
  }
  invalidField = field;
  previousDescription = field.getAttribute("aria-describedby");
  field.setAttribute("aria-describedby", [previousDescription, "error"].filter(Boolean).join(" "));
  field.setAttribute("aria-invalid", "true");
  const label = field.labels[0]?.firstChild?.textContent.trim();
  el("error").textContent = label ? label + ": " + field.validationMessage : field.validationMessage;
  field.focus();
}, true);

function clearCorrectedFieldError() {
  if (invalidField && (!invalidField.willValidate || invalidField.validity.valid)) clearFieldError();
}

form.addEventListener("input", clearCorrectedFieldError);
form.addEventListener("change", clearCorrectedFieldError);
form.addEventListener("submit", clearFieldError);

async function fetchJson(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const detail = data.detail;
    const error = new Error(Array.isArray(detail) ?
      detail.map(x => x.loc.slice(1).join(".") + ": " + x.msg).join("\n") : detail || "HTTP " + response.status);
    error.status = response.status;
    error.detail = detail;
    throw error;
  }
  return response.json();
}

async function selectProject() {
  const {shared, projects} = await fetchJson("/v1/projects");
  if (!shared) return null;
  if (!projects.length) throw new Error("You do not have access to a project.");
  const select = el("project");
  for (const project of projects) select.add(new Option(project.name, project.id));
  const requested = pageParams.get("project");
  const selected = requested ?? projects[0].id;
  select.value = selected;
  el("project-control").hidden = false;
  select.onchange = () => {
    const url = new URL(location.href);
    url.searchParams.set("project", select.value);
    url.searchParams.delete("run");
    location.assign(url);
  };
  if (!select.value) throw new Error("You do not have access to the requested project.");
  if (!requested) {
    const url = new URL(location.href);
    url.searchParams.set("project", selected);
    history.replaceState(null, "", url);
  }
  return selected;
}

const projectReady = selectProject().catch(error => {
  const message = el("project-message");
  message.textContent = error.message;
  message.hidden = false;
  throw error;
});

async function request(path, options) {
  return requestForProject(await projectReady, path, options);
}

function requestForProject(project, path, options) {
  const url = new URL(path, location.origin);
  if (project) url.searchParams.set("project", project);
  const headers = new Headers(options?.headers);
  if (options?.method) headers.set("X-QBT-Request", "1");
  return fetchJson(url, {...options, headers});
}

let nextCursor = null;
let historyRequest = 0;

function runUrl(id) {
  const url = new URL(location.href);
  url.searchParams.set("run", id);
  return url;
}

function runLink(id, text) {
  const link = document.createElement("a");
  link.href = runUrl(id).search;
  link.textContent = text;
  link.addEventListener("click", event => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openRun(id);
    el("result-title").focus();
  });
  return link;
}

function originLink(run) {
  const link = runLink(run.origin_run_id, run.origin_run_id.slice(0, 8));
  return [run.origin_kind === "repeat" ? "Exact repeat of run " : "Copy of run ", link];
}

function markHistorySelection() {
  for (const row of el("past-runs").children) {
    const link = row.firstElementChild;
    if (row.dataset.id === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

async function loadHistory(append = false) {
  const token = ++historyRequest;
  const cursor = append ? nextCursor : null;
  const list = el("past-runs");
  el("older").disabled = true;
  try {
    const page = await request("/v1/runs" + (cursor ? "?before=" + encodeURIComponent(cursor) : ""));
    if (token !== historyRequest) return;
    if (!append) list.replaceChildren();
    for (const run of page.runs) {
      const row = document.createElement("li");
      row.dataset.id = run.id;
      const link = runLink(run.id,
        (run.search ? "Search · " : run.windows ? "Walk-forward · " : "") + (run.strategy === "all" ? "All strategies" : run.strategy) + " · " + run.id.slice(0, 8));
      const details = document.createElement("span");
      const daily = run.daily_limit == null ? "" : " · daily limit " + run.daily_limit;
      details.textContent = new Date(run.created_at).toLocaleString() + " · capital " + run.capital + daily;
      const state = document.createElement("span");
      state.className = "run-state";
      state.textContent = run.state;
      row.append(link, details, state);
      if (run.origin_run_id) {
        const origin = document.createElement("span");
        origin.append(...originLink(run));
        row.append(origin);
      }
      list.append(row);
    }
    markHistorySelection();
    nextCursor = page.next;
    el("older").hidden = !nextCursor;
    el("history-message").textContent = list.children.length ? "" : "No runs yet.";
  } catch (err) {
    if (token === historyRequest) el("history-message").textContent = "Could not load history. " + err.message;
  } finally {
    if (token === historyRequest) el("older").disabled = false;
  }
}

el("history-refresh").onclick = () => loadHistory();
el("older").onclick = () => loadHistory(true);
loadHistory();

const stageLabels = {
  queued: "Waiting for a worker",
  loading: "Loading dataset and run settings",
  running: "Executing",
  simulating: "Executing simulation",
  rendering: "Generating reports",
  publishing: "Publishing artifacts",
  retrying: "Worker lease expired · waiting for another attempt",
  published: "Artifacts published",
  failed: "Run failed",
  cancelled: "Run cancelled",
};
const errorLabels = {
  build_unavailable: "Build no longer deployed",
  engine_error: "Simulation error",
  execution_timeout: "Execution timed out",
  publication: "Artifact publication failed",
  retry_limit: "Worker retry limit reached",
  worker_io: "Worker input/output error",
};
const unitLabels = {bars: "bars", portfolios: "portfolios", windows: "windows", trials: "trials"};

function duration(seconds) {
  if (seconds < 1) return "<1 s";
  const whole = Math.floor(seconds);
  const minutes = Math.floor(whole / 60);
  return minutes ? minutes + " min " + whole % 60 + " s" : whole + " s";
}

function renderProgress(run) {
  const progress = run.progress;
  el("run-progress").hidden = !progress;
  if (!progress) return;

  const stage = stageLabels[progress.stage] || stageLabels.running;
  const attempt = run.attempt > 0 ? "Attempt " + run.attempt + " · " : "";
  const takeover = run.attempt > 1 ? " · previous attempt expired" : "";
  const stageText = attempt + stage + takeover;
  if (el("progress-stage").textContent !== stageText) el("progress-stage").textContent = stageText;
  const active = run.state === "queued" || run.state === "running";
  const measured = active && progress.unit && progress.total > 0 && (progress.completed < progress.total || progress.unit === "trials");
  const meter = el("progress-meter");
  const count = el("progress-count");
  meter.hidden = !active;
  count.hidden = !measured;
  if (measured) {
    if (meter.max !== progress.total) meter.max = progress.total;
    if (!meter.hasAttribute("value") || meter.value !== progress.completed) meter.value = progress.completed;
    count.textContent = progress.completed + " of " + progress.total + " " + unitLabels[progress.unit];
  } else {
    meter.removeAttribute("value");
    meter.removeAttribute("max");
  }
  const times = [];
  if (run.queue_seconds != null) times.push("Queue time " + duration(run.queue_seconds));
  if (run.execution_seconds != null) times.push("Attempt time " + duration(run.execution_seconds));
  el("progress-timing").textContent = times.join(" · ");
  el("error-class").textContent = errorLabels[run.error_class] || "";
}

async function refresh() {
  const current = ++generation;
  clearTimeout(timer);
  el("retry").hidden = true;
  if (!active) return;
  try {
    const run = await request("/v1/runs/" + encodeURIComponent(active));
    if (current !== generation) return;
    const cancellable = run.state === "queued" || run.state === "running";
    const sameActiveState = cancellable && selectedRun?.id === run.id && selectedRun?.state === run.state;
    if (selectedRun?.id !== run.id) {
      renderSettings(settings, run, ruleCatalog);
      if (run.origin_run_id) el("run-origin").append(...originLink(run));
    }
    selectedRun = run;
    updateRunActions();
    if (el("state").textContent !== run.state) el("state").textContent = run.state;
    renderProgress(run);
    const rowState = el("past-runs").querySelector(`[data-id="${run.id}"] .run-state`);
    if (rowState && rowState.textContent !== run.state) rowState.textContent = run.state;
    el("diagnostic").textContent = run.error || "";
    el("cancel-run").hidden = !cancellable;
    if (cancellable) timer = setTimeout(refresh, POLL_INTERVAL_MS);
    if (sameActiveState) return;

    el("metadata").replaceChildren();
    for (const [label, value] of [["Run ID",run.id], ["Dataset ID",run.dataset],
      ["Symbol",run.symbol], ["Quote currency",run.quote_currency]]) {
      if (value == null) continue;
      const key = document.createElement("dt"), item = document.createElement("dd");
      key.textContent = label;
      item.textContent = value;
      el("metadata").append(key, item);
    }
    el("artifacts").replaceChildren();
    for (const [name, url] of Object.entries(run.artifacts)) {
      const link = document.createElement("a");
      link.href = url;
      link.textContent = run.options.search && name === "report.html" ? "Download HTML heatmap" :
        run.options.windows && name === "summary.json" ? "Download window metrics" : labels[name] || name;
      el("artifacts").append(link);
    }
    el("windows-result").hidden = true;
    el("search-result").hidden = true;
    if (run.options.search) {
      comparison.reset();
      if (run.artifacts["search.json"]) {
        const data = await request(run.artifacts["search.json"]);
        if (current !== generation) return;
        const byId = new Map(data.trials.map(trial => [trial.id, trial]));
        const rows = data.ranking.slice(0, 10).map(id => {
          const trial = byId.get(id);
          const row = document.createElement("tr");
          for (const value of [id, JSON.stringify(trial.parameters), trial.score ?? "N/A"]) {
            row.insertCell().textContent = value;
          }
          return row;
        });
        el("search-rows").replaceChildren(...rows);
        el("search-result").hidden = false;
      }
    } else if (run.options.windows) {
      comparison.reset();
      if (run.artifacts["summary.json"]) {
        const data = await request(run.artifacts["summary.json"]);
        if (current !== generation) return;
        const percent = n => (n * 100).toFixed(2) + "%";
        el("window-average").textContent = "Arithmetic mean of independent window returns: " + percent(data.mean_return);
        const rows = data.windows.map(w => {
          const row = document.createElement("tr");
          for (const value of [w.bounds.test_start, w.bounds.test_last, w.initial_capital, w.final_equity.toFixed(2),
                               percent(w.total_return), percent(w.max_drawdown)]) {
            row.insertCell().textContent = value;
          }
          return row;
        });
        el("window-rows").replaceChildren(...rows);
        el("windows-result").hidden = false;
      }
    } else {
      void comparison.show(run);
    }
  } catch (err) {
    if (current !== generation) return;
    if (!selectedRun) el("state").textContent = "Run unavailable";
    el("diagnostic").textContent = err.message;
    el("retry").hidden = false;
  }
}

function updateRunActions() {
  const ruleDocument = Boolean(selectedRun?.options?.rule?.schema);
  el("edit-copy").hidden = !selectedRun;
  el("repeat-run").hidden = selectedRun?.resolved_spec == null;
  el("edit-copy").disabled = !optionsReady || working || (ruleDocument && !ruleEditor);
  el("repeat-run").disabled = working;
  el("start").disabled = !optionsReady || working || (editingRuleDocument() && !ruleValid);
  el("download-rule").disabled = !editingRuleDocument() || !ruleValid || working;
  ruleDrafts?.update();
  el("validate-dataset").disabled = working || !el("file").files.length;
}

function setWorking(value) {
  working = value;
  updateRunActions();
}

function selectRun(id) {
  if (id === active) return;
  ++generation;
  clearTimeout(timer);
  el("windows-result").hidden = true;
  el("search-result").hidden = true;
  comparison.reset();
  active = id;
  selectedRun = null;
  updateRunActions();
  markHistorySelection();
  el("run-action-error").textContent = "";
  el("cancel-error").textContent = "";
  el("cancel-run").hidden = true;
  el("retry").hidden = true;
  el("metadata").replaceChildren();
  el("run-origin").replaceChildren();
  el("artifacts").replaceChildren();
  el("diagnostic").textContent = "";
  el("state").textContent = id ? "Loading run…" : "Waiting for a run";
  renderProgress({});
  renderSettings(settings);
  if (id) return refresh();
}

function openRun(id) {
  if (id === active) return;
  history.pushState(null, "", runUrl(id));
  return selectRun(id);
}

window.addEventListener("popstate", () => selectRun(new URLSearchParams(location.search).get("run")));

el("repeat-run").onclick = async () => {
  const source = selectedRun;
  if (working || source?.resolved_spec == null) return;
  setWorking(true);
  el("run-action-error").textContent = "";
  try {
    const run = await request("/v1/runs/" + encodeURIComponent(source.id) + "/repeat", {method:"POST"});
    loadHistory();
    if (source.id === active) await openRun(run.id);
  } catch (err) {
    if (source.id === active) el("run-action-error").textContent = err.message;
  } finally {
    setWorking(false);
  }
};

function draftValues() {
  const values = [];
  for (const control of form.elements) {
    if (control instanceof HTMLSelectElement || control instanceof HTMLTextAreaElement) values.push(control.value);
    if (control instanceof HTMLInputElement) {
      if (control.type === "file") values.push(control.files[0]);
      else values.push(["checkbox", "radio"].includes(control.type) ? control.checked : control.value);
    }
  }
  if (editingRuleDocument()) values.push(JSON.stringify(ruleEditor.document()));
  return values;
}

function runToDraft(options) {
  return {
    evaluation: options.search ? "search" : options.windows ? "windows" : "standard",
    search: options.search ?? defaultSearch,
    windows: options.windows,
    params: {strategy: options.strategy, values: {...options.params}},
  };
}

el("edit-copy").onclick = async () => {
  const source = selectedRun;
  if (working || !optionsReady || !source) return;
  setWorking(true);
  el("run-action-error").textContent = "";
  try {
    const strategy = form.elements.strategy;
    const rule = source.options.rule;
    const strategyValue = rule?.schema ? DOCUMENT_STRATEGY : source.options.strategy;
    if (![...strategy.options].some(option => option.value === strategyValue)) {
      throw new Error("This strategy is unavailable in the current catalog.");
    }
    if (!catalog.has(source.dataset)) {
      const dataset = await request("/v1/datasets/" + encodeURIComponent(source.dataset));
      if (source.id !== active) return;
      rememberDataset(dataset);
    }
    const values = draftValues();
    const dirty = values.length !== cleanDraft.length || values.some((value, index) => value !== cleanDraft[index]);
    if (dirty && !window.confirm("Replace the current draft with a copy of this run?")) return;
    const {evaluation, search, windows, params} = runToDraft(source.options);
    el("evaluation").value = evaluation;
    el("search-request").value = JSON.stringify(search, null, 2);
    el("evaluation").dispatchEvent(new Event("change"));
    if (windows) {
      el("train-months").value = windows.train_months;
      el("test-months").value = windows.test_months;
      el("step-months").value = windows.step_months;
    }
    if (rule?.schema) {
      ruleDrafts?.reset();
      ruleEditor.load(rule);
    } else if (rule) {
      el("rule-name").value = rule.name;
      el("rule-revision").value = rule.revision;
      el("rule-condition").value = rule.buy_when;
      el("rule-amount").value = rule.amount;
      el("rule-amount").dispatchEvent(new Event("input"));
    }
    strategy.value = strategyValue;
    strategy.dispatchEvent(new Event("change"));
    for (const [name, savedDefault] of formDefaults) {
      const input = form.elements.namedItem(name);
      const nested = Object.hasOwn(params.values, name) ? params.values[name] : undefined;
      const value = input.type === "number" && typeof nested === "number" ? nested :
        Object.hasOwn(source.options, name) ? source.options[name] : savedDefault;
      if (input.type === "checkbox") input.checked = value;
      else input.value = value ?? "";
      input.dispatchEvent(new Event("input"));
    }
    datasetSelect.value = source.dataset;
    el("file").value = "";
    el("symbol").value = "";
    el("quote-currency").value = "";
    showCoverage();
    clearFieldError();
    el("error").textContent = "";
    copySource = source.id;
    copiedParams = params;
    cleanDraft = draftValues();
    el("copy-note").textContent = "Editing a copy of run " + source.id.slice(0, 8) + ".";
    strategy.focus({preventScroll: true});
    el("copy-note").scrollIntoView({block: "center"});
  } catch (err) {
    if (source.id === active) el("run-action-error").textContent = err.message;
  } finally {
    setWorking(false);
  }
};

el("cancel-run").onclick = async () => {
  const id = active;
  el("cancel-run").disabled = true;
  el("cancel-error").textContent = "";
  try {
    await request("/v1/runs/" + encodeURIComponent(id) + "/cancel", {method:"POST"});
  } catch (err) {
    if (id === active) el("cancel-error").textContent = err.message;
  } finally {
    if (id === active) await refresh();
    el("cancel-run").disabled = false;
  }
};
el("retry").onclick = refresh;
selectRun(pageParams.get("run"));

const catalog = new Map();
const datasetSelect = el("dataset");

function rememberDataset(dataset) {
  const name = [dataset.symbol, dataset.quote_currency].filter(Boolean).join(" / ");
  const coverage = dataset.row_count == null ? "Coverage unknown" :
    `${formatBars(dataset.row_count, dataset.timeframe)} (${dataset.start.slice(0, 10)} to ${dataset.end.slice(0, 10)} UTC)`;
  const label = [name, coverage, dataset.format.toUpperCase(), dataset.id.slice(0, 12)].filter(Boolean).join(" · ");
  let option = catalog.get(dataset.id)?.option;
  if (option) option.text = label;
  else {
    option = new Option(label, dataset.id);
    datasetSelect.add(option);
  }
  catalog.set(dataset.id, {dataset, option});
}

function formatBars(count, timeframe) {
  return `${count.toLocaleString()} ${timeframe && timeframe !== "1h" ? timeframe : "hourly"} ${count === 1 ? "bar" : "bars"}`;
}

function selectedWindows() {
  if (el("evaluation").value !== "windows") return null;
  return {train_months: el("train-months").valueAsNumber,
          test_months: el("test-months").valueAsNumber, step_months: el("step-months").valueAsNumber};
}

function requiredBars(windows, timeframe) {
  const barsPerDay = {"1m": 1440, "5m": 288, "15m": 96, "30m": 48, "1h": 24, "4h": 6, "1d": 1};
  return (windows.train_months + windows.test_months) * 30 * barsPerDay[timeframe ?? "1h"];
}

function coverageError(dataset, windows) {
  if (!dataset || !windows) return "";
  if (dataset.row_count == null) return "Re-upload this dataset to validate its coverage for walk-forward.";
  const required = requiredBars(windows, dataset.timeframe);
  if (dataset.row_count >= required) return "";
  return `Walk-forward requires at least ${formatBars(required, dataset.timeframe)}. Choose a longer dataset or shorten the history offset or test length.`;
}

function showCoverage() {
  const saved = catalog.get(datasetSelect.value)?.dataset;
  const windows = selectedWindows();
  const validMonths = !windows || ["train-months", "test-months", "step-months"].every(id => el(id).validity.valid);
  let note = "";
  if (saved) {
    note = saved.row_count == null ? "Coverage is unavailable for this dataset." :
      `${formatBars(saved.row_count, saved.timeframe)} · ${saved.start} to ${saved.end} (UTC).`;
    if (!validMonths) note += " Enter valid window lengths to check coverage.";
    else if (windows) note += " " + (coverageError(saved, windows) ||
      `Fits the selected walk-forward settings (${formatBars(requiredBars(windows, saved.timeframe), saved.timeframe)} required).`);
    else if (saved.row_count != null) note += " Fits full dataset evaluation.";
  }
  el("dataset-note").textContent = note;
  el("dataset-identity").hidden = !saved;
  el("dataset-id").textContent = saved?.id ?? "";
  updateRunActions();
}

datasetSelect.onchange = () => {
  if (datasetSelect.value) el("file").value = "";
  el("validation-message").textContent = "";
  showCoverage();
};

el("file").onchange = () => {
  if (el("file").files.length) datasetSelect.value = "";
  el("validation-message").textContent = "";
  showCoverage();
};

el("window-options").addEventListener("input", showCoverage);

request("/v1/datasets").then(({datasets}) => {
  for (const dataset of datasets) {
    if (!catalog.has(dataset.id)) rememberDataset(dataset);
  }
}).catch(err => {
  el("dataset-note").textContent = "Could not load saved datasets. " + err.message;
});

function addStrategyParameter(parameter) {
  const input = document.createElement("input");
  input.type = "number";
  input.name = parameter.id;
  input.step = parameter.type === "integer" ? "1" : "any";
  input.required = parameter.default !== null;
  if (parameter.default === null) input.placeholder = "Strategy default";
  else input.value = parameter.default;
  if (parameter.minimum !== undefined) input.min = parameter.minimum;
  if (parameter.maximum !== undefined) input.max = parameter.maximum;
  input.addEventListener("input", () => {
    const value = input.valueAsNumber;
    const minimum = parameter.exclusive_minimum;
    const maximum = parameter.exclusive_maximum;
    input.setCustomValidity(
      value <= minimum ? "Enter a value greater than " + minimum + "." :
      value >= maximum ? "Enter a value less than " + maximum + "." : ""
    );
  });
  const label = document.createElement("label");
  label.title = parameter.description;
  label.append(parameter.label, input);
  const field = document.createElement("div");
  field.append(label);
  el(parameter.advanced ? "strategy-settings" : "strategy-primary").append(field);
  return {field, input};
}

function scheduleRuleValidation() {
  clearTimeout(ruleValidationTimer);
  ruleValidation?.abort();
  ruleValidation = null;
  ruleValid = false;
  const status = el("rule-validation-status");
  status.textContent = "";
  updateRunActions();
  if (!editingRuleDocument()) return;
  const fieldErrors = ruleEditor.numberErrors();
  if (fieldErrors.length) {
    ruleEditor.showErrors(fieldErrors);
    status.textContent = "Correct the highlighted rule fields.";
    return;
  }
  ruleEditor.clearErrors();
  const controller = new AbortController();
  ruleValidation = controller;
  status.textContent = "Checking rule…";
  ruleValidationTimer = setTimeout(async () => {
    try {
      const result = await request("/v1/rules/validate", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(ruleEditor.document()), signal: controller.signal,
      });
      if (ruleValidation !== controller) return;
      ruleValid = result.valid === true;
      ruleEditor.showErrors(result.errors ?? []);
      status.textContent = ruleValid ? "Rule is valid." : "Correct the highlighted rule fields.";
    } catch (error) {
      if (ruleValidation !== controller) return;
      ruleEditor.showErrors([{path: "", message: error.message}]);
      status.textContent = "Rule validation unavailable.";
    } finally {
      if (ruleValidation === controller) updateRunActions();
    }
  }, 300);
}

function showRuleSubmissionErrors(error) {
  const prefix = ["body", "options", "rule"];
  if (error.status !== 422 || !Array.isArray(error.detail)) return false;
  const errors = error.detail.filter(item => prefix.every((part, i) => item.loc?.[i] === part))
    .map(item => ({path: item.loc.slice(prefix.length)
      .reduce((path, part) => typeof part === "number" ? path + "[" + part + "]" :
        path ? path + "." + part : part, ""), message: item.msg}));
  if (!errors.length) return false;
  ruleEditor.showErrors(errors);
  el("rule-validation-status").textContent = "Correct the highlighted rule fields.";
  ruleValid = false;
  updateRunActions();
  return true;
}

async function setup() {
  const project = await projectReady;
  const schema = await requestForProject(project, "/v1/run-options");
  const catalog = schema.strategy_catalog;
  ruleCatalog = catalog.rule_document;
  ruleStrategy = catalog.user_rule_id;
  const strategy = form.elements.strategy;
  strategy.replaceChildren();
  for (const {id} of catalog.strategies) {
    strategy.add(new Option(id, id));
  }
  el("rule-amount").addEventListener("input", ({target}) => {
    target.setCustomValidity(target.valueAsNumber <= 0 ? "Enter a positive buy amount." : "");
  });
  strategy.add(new Option("Define a bar rule", ruleStrategy));
  if (ruleCatalog) {
    strategy.add(new Option("Build a rule", DOCUMENT_STRATEGY));
    ruleEditorFields = el("document-editor-fields");
    ruleEditor = createRuleEditor(ruleEditorFields, ruleCatalog);
    ruleEditor.onChange(scheduleRuleValidation);
    if (schema.rule_drafting === true) {
      ruleDrafts = setupRuleDrafts({
        request,
        current: () => editingRuleDocument() && !working ? JSON.stringify(ruleEditor.document()) : null,
        apply(result) {
          clearTimeout(ruleValidationTimer);
          ruleValidation?.abort();
          ruleValidation = null;
          ruleEditor.load(result.document, {draft: true});
          const fieldErrors = ruleEditor.numberErrors();
          ruleValid = result.valid === true && !fieldErrors.length;
          ruleEditor.showErrors(result.diagnostics?.length ? result.diagnostics : fieldErrors);
          el("rule-validation-status").textContent = ruleValid ? "Rule is valid." : "Correct the highlighted rule fields.";
          updateRunActions();
        },
      });
    }
    el("download-rule").onclick = () => {
      if (!ruleValid || !editingRuleDocument() || working) return;
      const rule = ruleEditor.document();
      const url = URL.createObjectURL(new Blob([JSON.stringify(rule, null, 2) + "\n"], {type: "application/json"}));
      const link = document.createElement("a");
      link.href = url;
      const name = /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(rule.name) ? rule.name : "rule";
      link.download = name + "-r" + rule.revision + ".json";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
  }
  if (selectedRun) renderSettings(settings, selectedRun, ruleCatalog);
  strategy.add(new Option("Compare all strategies", catalog.comparison_id));
  strategy.value = catalog.default_strategy;
  for (const [name, field] of Object.entries(schema.properties)) {
    const input = form.elements.namedItem(name);
    if (!input || field.default == null) continue;
    if (input.type === "checkbox") input.checked = field.default;
    else input.value = field.default;
  }
  const parameters = catalog.parameters.map(addStrategyParameter);
  function showStrategyFields() {
    const custom = strategy.value === catalog.user_rule_id;
    el("rule-editor").disabled = !custom;
    el("rule-editor").hidden = !custom;
    const editingDocument = editingRuleDocument();
    el("document-editor").hidden = !editingDocument;
    el("document-editor").disabled = !editingDocument;
    if (editingDocument) {
      if (!ruleEditorFields.isConnected) el("rule-validation-status").before(ruleEditorFields);
    } else {
      ruleEditorFields?.remove();
    }
    const selected = catalog.strategies.find(item => item.id === strategy.value);
    const searching = el("evaluation").value === "search";
    const ids = (selected?.tunable_parameters ?? []).map(parameter => parameter.id).filter(id => id !== "order_amount");
    el("search-parameters").textContent = ids.length ? "Tunable parameter IDs: " + ids.join(", ") : "No search parameters available.";
    for (const {field, input} of parameters) {
      const applies = (!searching || input.name === "order_amount") &&
        (strategy.value === catalog.comparison_id || selected?.parameter_ids.includes(input.name));
      field.hidden = !applies;
      input.disabled = !applies;
    }
  }
  el("evaluation").onchange = () => {
    const windows = el("evaluation").value === "windows";
    const searching = el("evaluation").value === "search";
    el("window-options").disabled = !windows;
    el("window-options").hidden = !windows;
    el("search-options").disabled = !searching;
    el("search-options").hidden = !searching;
    for (const option of strategy.options) {
      option.disabled = ((windows || searching) && option.value === catalog.comparison_id) ||
        (searching && [catalog.user_rule_id, DOCUMENT_STRATEGY].includes(option.value));
    }
    if (strategy.selectedOptions[0]?.disabled) strategy.value = catalog.default_strategy;
    showStrategyFields();
    showCoverage();
  };
  strategy.addEventListener("change", () => {
    ruleDrafts?.reset();
    showStrategyFields();
    scheduleRuleValidation();
  });
  showStrategyFields();
  for (const input of form.querySelectorAll('input[name][type="number"], input[name][type="checkbox"]')) {
    formDefaults.set(input.name, input.type === "checkbox" ? input.checked : input.value);
  }
  cleanDraft = draftValues();
  optionsReady = true;
  form.onsubmit = event => submitRun(event, project);
  updateRunActions();
}

function setSubmitting(value) {
  el("run-inputs").disabled = value;
  el("project").disabled = value;
  setWorking(value);
  if (!value) showCoverage();
}

async function uploadDataset(project, file) {
  if (!file || file.size === 0 || file.size > 8 * 1024 * 1024) {
    throw new Error("Select a saved dataset or choose a non-empty CSV or Parquet file up to 8 MiB.");
  }
  const extension = file.name.match(/\.(csv|parquet)$/i)?.[1].toLowerCase();
  if (!extension) {
    throw new Error("Export your data as a .csv or .parquet file, then choose the exported file.");
  }
  const contentType = extension === "parquet" ? "application/vnd.apache.parquet" : "text/csv";
  const uploadQuery = new URLSearchParams();
  const symbol = el("symbol").value.trim();
  const quote = el("quote-currency").value.trim();
  if (symbol) uploadQuery.set("symbol", symbol);
  if (quote) uploadQuery.set("quote_currency", quote);
  const dataset = await requestForProject(project, "/v1/datasets?" + uploadQuery,
    {method:"POST", headers:{"Content-Type":contentType}, body:file});
  rememberDataset(dataset);
  datasetSelect.value = dataset.id;
  el("file").value = "";
  el("symbol").value = "";
  el("quote-currency").value = "";
  return dataset;
}

el("validate-dataset").onclick = async () => {
  if (working) return;
  const file = el("file").files[0];
  const message = el("validation-message");
  message.textContent = "Validating dataset…";
  setSubmitting(true);
  try {
    await uploadDataset(await projectReady, file);
    message.textContent = "Dataset validated and saved.";
  } catch (err) {
    message.textContent = err.message;
  } finally {
    setSubmitting(false);
  }
};

async function submitRun(event, project) {
  event.preventDefault();
  const isRuleDocument = editingRuleDocument();
  if (working || !optionsReady || (isRuleDocument && !ruleValid)) return;
  const previousRun = active;
  const file = el("file").files[0];
  const datasetId = datasetSelect.value;
  el("error").textContent = "";
  if (!datasetId && !file) {
    el("error").textContent = "Select a saved dataset or choose a non-empty CSV or Parquet file up to 8 MiB.";
    return;
  }
  const options = {strategy: form.elements.strategy.value, limit_includes_fees: form.elements.limit_includes_fees.checked};
  if (isRuleDocument) {
    options.strategy = ruleStrategy;
    options.rule = ruleEditor.document();
  } else if (!el("rule-editor").disabled) {
    options.rule = {name: el("rule-name").value, revision: el("rule-revision").valueAsNumber,
                    buy_when: el("rule-condition").value, amount: el("rule-amount").valueAsNumber};
  }
  for (const input of form.querySelectorAll('input[name][type="number"]')) {
    if (!input.disabled && input.value !== "") options[input.name] = input.valueAsNumber;
  }
  const searching = el("evaluation").value === "search";
  if (copiedParams?.strategy === options.strategy) {
    const params = {...copiedParams.values};
    for (const [name, value] of Object.entries(params)) {
      const field = form.elements.namedItem(name);
      if (field?.type !== "number" || typeof value !== "number") continue;
      if (searching && field.disabled) {
        // Search hides execution controls but uses their copied values as fixed parameters.
        // Preserve edits made before the mode switch, including clearing an override.
        if (field.value === "" && !field.validity.badInput) delete params[name];
        else params[name] = field.valueAsNumber;
      } else if (!field.disabled) {
        // The visible control supplies a flat option only after it has been edited.
        if (field.valueAsNumber === value) delete options[name];
        else delete params[name];
      }
    }
    if (Object.keys(params).length) options.params = params;
  }
  const payload = {dataset: datasetId, options};
  const windows = selectedWindows();
  if (windows) payload.windows = windows;
  if (searching) {
    try {
      payload.search = JSON.parse(el("search-request").value);
      if (!payload.search || typeof payload.search !== "object" || Array.isArray(payload.search)) {
        throw new Error("Expected an object");
      }
      const seed = payload.search.method?.random?.seed;
      if (typeof seed === "number" && Number.isInteger(seed) && !Number.isSafeInteger(seed)) {
        throw new Error("Use the API to submit a random seed outside JavaScript’s exact integer range.");
      }
    } catch (err) {
      el("error").textContent = "Enter a search specification as a JSON object. " + err.message;
      el("search-request").focus();
      return;
    }
  }
  const progress = el("submission-progress");
  el("validation-message").textContent = "";
  setSubmitting(true);
  let incompatible = false;
  try {
    let dataset = catalog.get(datasetId)?.dataset;
    if (!datasetId) {
      progress.textContent = "Uploading dataset…";
      dataset = await uploadDataset(project, file);
      payload.dataset = dataset.id;
    }
    incompatible = Boolean(coverageError(dataset, windows));
    if (incompatible) return;
    progress.textContent = "Submitting run…";
    if (copySource) payload.origin_run_id = copySource;
    const run = await requestForProject(project, "/v1/runs",
      {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)});
    copySource = null;
    copiedParams = null;
    cleanDraft = draftValues();
    el("copy-note").textContent = "";
    loadHistory();
    if (previousRun === active) await openRun(run.id);
  } catch (err) {
    if (!isRuleDocument || !editingRuleDocument() || !showRuleSubmissionErrors(err)) {
      el("error").textContent = err.message;
    }
  } finally {
    progress.textContent = "";
    setSubmitting(false);
    if (incompatible) datasetSelect.focus();
  }
}
setup().catch(err => { el("error").textContent = "Could not load run options. Reload to retry. " + err.message; });
