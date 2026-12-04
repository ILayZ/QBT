import {createRuleEditor} from "./rule-editor.js";

const executionFields = [
  ["Initial capital", "initial_capital", "capital"],
  ["Fee (fraction)", "trading_fee", "fee"],
  ["Slippage (fraction)", "slippage", "slippage"],
  ["Annual risk-free rate", "risk_free_rate", "risk_free"],
];
const budgetFields = [
  ["Order amount override", "entry_amount", "order_amount", "Use strategy sizing"],
  ["Daily buy limit", "daily_limit", "daily_limit", "Unlimited"],
  ["Minimum order", "min_notional", "min_notional", "None"],
  ["Include fees in daily limit", "include_fees", "limit_includes_fees"],
];
const strategyLabels = {
  DCA: {interval_hours: "DCA interval (hours)", amount: "Order amount"},
  DipDCA: {daily_allocation: "Daily reserve allocation", lookback_hours: "Lookback (hours)", drop_fraction: "Drop threshold (fraction)"},
  VolAdjustedDCA: {base_amount: "Hourly base amount", vol_lookback: "Volatility lookback (hours)", vol_multiplier_max: "Maximum volatility multiplier"},
  MomentumSMA: {lookback: "SMA lookback (hours)", buy_threshold: "Buy threshold (fraction)", sell_threshold: "Sell threshold (fraction)"},
  RegimeSwitch: {fast_sma: "Fast SMA (hours)", slow_sma: "Slow SMA (hours)", buy_regime: "Buy regime", sell_regime: "Sell regime"},
};
const legacyParameters = [
  ["dca_interval", "DCA interval (hours)", ["DCA"]],
  ["dca_amount", "DCA amount", ["DCA", "DipDCA", "VolAdjustedDCA"]],
  ["dip_lookback", "DipDCA lookback (hours)", ["DipDCA"]],
  ["dip_percent", "DipDCA drop (%)", ["DipDCA"]],
];

function addSetting(list, label, value) {
  if (value == null) return;
  const key = document.createElement("dt");
  const item = document.createElement("dd");
  key.textContent = label;
  item.textContent = typeof value === "boolean" ? (value ? "Yes" : "No") : value;
  list.append(key, item);
}

function addFields(list, fields, resolved, options) {
  const values = resolved ?? options;
  for (const [label, resolvedKey, optionKey, empty] of fields) {
    const key = resolved ? resolvedKey : optionKey;
    if (Object.hasOwn(values, key)) addSetting(list, label, values[key] ?? empty);
  }
}

export function renderSettings(section, run, ruleCatalog) {
  section.hidden = !run;
  const settings = section.querySelector("dl");
  const parameters = section.querySelector("details");
  const strategies = parameters.querySelector("div");
  let ruleView = section.querySelector("[data-rule-document]");
  if (!ruleView) {
    ruleView = document.createElement("section");
    ruleView.dataset.ruleDocument = "true";
    ruleView.setAttribute("aria-label", "Rule document (read-only)");
    settings.after(ruleView);
  }
  settings.replaceChildren();
  strategies.replaceChildren();
  ruleView.hidden = true;
  ruleView.replaceChildren();
  parameters.open = false;
  if (!run) return;

  const manifest = run.resolved_spec?.manifest;
  const spec = manifest?.spec;
  const search = run.resolved_spec?.search;
  const {options} = run;
  section.querySelector("p").hidden = Boolean(spec || search);
  const windows = spec ? manifest.windows : options.windows;
  const strategy = options.strategy === "all" ? "Compare all strategies" : options.strategy;
  addSetting(settings, "Strategy", options.rule?.name ?? strategy);
  if (options.rule?.schema) {
    addSetting(settings, "Revision", options.rule.revision);
    addSetting(settings, "Position", options.rule.position ?? "accumulate");
    if (ruleCatalog) {
      createRuleEditor(ruleView, ruleCatalog, {readOnly: true}).load(options.rule);
    } else {
      const fallback = document.createElement("pre");
      fallback.className = "rule-json-fallback";
      fallback.textContent = JSON.stringify(options.rule, null, 2);
      ruleView.append(fallback);
    }
    ruleView.hidden = false;
  }
  addSetting(settings, "Evaluation", search ? "Parameter search" : windows ? "Walk-forward" : "Full dataset");
  addFields(settings, executionFields, spec?.config ?? search?.config, options);
  addFields(settings, budgetFields, spec?.budget ?? search?.budget, options);
  if (windows) {
    addSetting(settings, "History offset (30-day months)", windows.train_months);
    addSetting(settings, "Test length (30-day months)", windows.test_months);
    addSetting(settings, "Window step (30-day months)", windows.step_months);
  }

  if (search) {
    const values = document.createElement("dl");
    addSetting(values, "Search space", JSON.stringify(search.space));
    addSetting(values, "Method", JSON.stringify(search.method));
    addSetting(values, "Objective", JSON.stringify(search.objective));
    addSetting(values, "Fixed parameters", JSON.stringify(search.fixed));
    strategies.append(values);
  } else if (spec) {
    for (const strategy of spec.strategies) {
      const [name, fields] = Object.entries(strategy)[0];
      const heading = document.createElement("h4");
      heading.textContent = name;
      const values = document.createElement("dl");
      for (const [key, value] of Object.entries(fields)) {
        addSetting(values, strategyLabels[name]?.[key] ?? key.replaceAll("_", " "), value);
      }
      if (name === "MomentumSMA" || name === "RegimeSwitch") {
        const amount = spec.budget.entry_amount ?? run.strategy_entry_defaults?.[name];
        addSetting(values, "Entry amount", amount ?? "Strategy default");
      }
      strategies.append(heading, values);
    }
  } else {
    const values = document.createElement("dl");
    for (const [key, label, applicable] of legacyParameters) {
      if (options.strategy === "all" || applicable.includes(options.strategy)) {
        addSetting(values, label, options[key]);
      }
    }
    if (values.childElementCount) strategies.append(values);
  }
  parameters.hidden = !strategies.childElementCount;
}
