let editorId = 0;

export function createRuleEditor(root, ruleCatalog, {readOnly = false} = {}) {
  const {operators, indicators, fields, positions, limits, schema} = ruleCatalog;
  const ops = new Map(operators.map(operator => [operator.op, operator]));
  const prefix = "document-rule-" + ++editorId;
  let errorId = 0;
  let labelId = 0;
  let baseRevision;
  let current;
  let revisionInput;
  let callback = () => {};

  const isRecord = value => value !== null && typeof value === "object" && !Array.isArray(value);

  function element(tag, value) {
    const node = document.createElement(tag);
    if (value) node.textContent = value;
    return node;
  }

  function pathElement(tag, path) {
    const node = element(tag);
    node.dataset.path = path;
    return node;
  }

  function defaultExpr(type) {
    return type === "bool" ? {op: "gt", left: defaultExpr("number"), right: {op: "const", value: 0}} :
      {op: "field", field: "close"};
  }

  function indicatorSpec(id) {
    const item = indicators.find(indicator => indicator.id === id);
    return {indicator: id, ...Object.fromEntries(item.parameters.map(parameter =>
      [parameter.id, Math.max(parameter.minimum, Math.min(20, parameter.maximum))]))};
  }

  function defaultOperator(op) {
    const operator = ops.get(op);
    if (operator.params?.value) return {op, value: 0};
    if (operator.params?.field) return {op, field: "close"};
    if (operator.params?.spec) return {op, spec: indicatorSpec(indicators[0].id), source: "close"};
    if (operator.variadic) return {op, args: Array.from({length: operator.min_args}, () => defaultExpr(operator.variadic))};
    const defaults = operator.args.map(defaultExpr);
    if (defaults.length === 1) return {op, arg: defaults[0]};
    return {op, left: defaults[0], right: defaults[1]};
  }

  function changed() {
    current.revision = baseRevision === null ? 1 : baseRevision + 1;
    revisionInput.value = current.revision;
    clearErrors();
    callback();
  }

  function labelled(parent, label, input, path) {
    const wrapper = element("label");
    const caption = element("span", label);
    caption.id = prefix + "-label-" + ++labelId;
    input.setAttribute("aria-labelledby", caption.id);
    wrapper.append(caption, input);
    if (path) {
      const field = pathElement("div", path);
      field.className = "rule-field";
      field.append(wrapper);
      parent.append(field);
    } else {
      parent.append(wrapper);
    }
    input.disabled = readOnly;
    return input;
  }

  function focusControl(path) {
    Array.from(root.querySelectorAll(".rule-node")).find(node => node.dataset.path === path)
      ?.querySelector("select")?.focus({preventScroll: true});
  }

  function replaceTree(path) {
    render();
    changed();
    if (path) focusControl(path);
  }

  function select(parent, label, values, active, handle, path) {
    const input = element("select");
    for (const {id, label: title} of values) input.add(new Option(title ?? id, id));
    const found = values.some(({id}) => id === active);
    if (!found) {
      const placeholder = new Option("Choose a supported option", "");
      placeholder.disabled = true;
      input.add(placeholder, 0);
    }
    input.value = found ? active : "";
    input.onchange = () => handle(input.value);
    return labelled(parent, label, input, path);
  }

  function number(parent, label, value, handle, {min, max, step = "any", path} = {}) {
    const input = element("input");
    input.type = "number";
    input.step = step;
    if (min != null) input.min = min;
    if (max != null) input.max = max;
    input.value = value ?? "";
    input.required = true;
    input.dataset.ruleNumber = "";
    input.oninput = () => { handle(Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : null); changed(); };
    return labelled(parent, label, input, path);
  }

  function button(parent, label, action, disabled = false) {
    const input = element("button", label);
    input.type = "button";
    input.disabled = readOnly || disabled;
    input.onclick = action;
    parent.append(input);
  }

  function expression(parent, expr, path, title, type, set, remove) {
    const node = pathElement("fieldset", path);
    node.className = "rule-node";
    node.append(element("legend", title));
    parent.append(node);
    const operator = isRecord(expr) ? ops.get(expr.op) : undefined;
    select(node, "Operator", operators.filter(option => option.returns === type)
      .map(option => ({id: option.op})), operator?.returns === type ? expr.op : undefined, op => {
      set(defaultOperator(op));
      replaceTree(path);
    }, path + ".op");
    if (!operator || operator.returns !== type) {
      node.append(element("p", "This expression is missing or unsupported."));
      if (remove) button(node, "Remove", remove.action, remove.disabled);
      return;
    }
    const fieldOptions = fields.map(id => ({id}));
    if (operator.params?.value) {
      number(node, "Value", expr.value, value => { expr.value = value; }, {path: path + ".value"});
    } else if (operator.params?.field) {
      select(node, "Field", fieldOptions, expr.field, field => { expr.field = field; changed(); }, path + ".field");
      number(node, "Offset", Object.hasOwn(expr, "offset") ? expr.offset : 0, offset => { expr.offset = offset; },
        {min: 0, max: limits.max_offset, step: 1, path: path + ".offset"});
    } else if (operator.params?.spec) {
      select(node, "Indicator", indicators, expr.spec?.indicator, id => {
        expr.spec = indicatorSpec(id);
        replaceTree(path);
      }, path + ".spec.indicator");
      const spec = indicators.find(indicator => indicator.id === expr.spec?.indicator);
      for (const parameter of spec?.parameters ?? []) {
        const label = parameter.label ?? parameter.id[0].toUpperCase() + parameter.id.slice(1);
        number(node, label, expr.spec[parameter.id], value => { expr.spec[parameter.id] = value; },
          {min: parameter.minimum, max: parameter.maximum, step: parameter.type === "integer" ? 1 : "any",
            path: path + ".spec." + parameter.id});
      }
      select(node, "Source", fieldOptions, expr.source ?? "close",
        source => { expr.source = source; changed(); }, path + ".source");
    } else if (operator.variadic) {
      const args = Array.isArray(expr.args) ? expr.args : [];
      args.forEach((child, i) => expression(node, child, path + ".args[" + i + "]",
        "Condition " + (i + 1), operator.variadic,
        value => { expr.args[i] = value; },
        {disabled: expr.args.length <= operator.min_args, action: () => {
          expr.args.splice(i, 1);
          replaceTree(path);
        }}));
      button(node, "Add condition", () => {
        if (!Array.isArray(expr.args)) expr.args = [];
        expr.args.push(defaultExpr(operator.variadic));
        replaceTree(path + ".args[" + (expr.args.length - 1) + "]");
      }, args.length >= operator.max_args);
    } else if (operator.args.length === 1) {
      expression(node, expr.arg, path + ".arg", "Condition", operator.args[0], value => { expr.arg = value; });
    } else {
      expression(node, expr.left, path + ".left", "Left operand", operator.args[0], value => { expr.left = value; });
      expression(node, expr.right, path + ".right", "Right operand", operator.args[1], value => { expr.right = value; });
    }
    if (remove) button(node, "Remove", remove.action, remove.disabled);
  }

  function render() {
    const body = element("div");
    body.className = "rule-document";
    const header = element("div");
    header.className = "fields";
    body.append(header);
    const name = element("input");
    name.value = current.name;
    name.required = true;
    name.pattern = "[A-Za-z][A-Za-z0-9_]{0,63}";
    name.oninput = () => { current.name = name.value; changed(); };
    labelled(header, "Rule name", name, "name");
    revisionInput = document.createElement("input");
    revisionInput.type = "number";
    revisionInput.readOnly = true;
    revisionInput.value = current.revision;
    labelled(header, "Revision", revisionInput, "revision");
    const position = pathElement("fieldset", "position");
    position.append(element("legend", "Position"));
    for (const value of positions) {
      const radio = element("input");
      radio.type = "radio";
      radio.name = prefix + "-position";
      radio.value = value;
      radio.checked = (current.position ?? "accumulate") === value;
      radio.onchange = () => { current.position = value; changed(); };
      labelled(position, value[0].toUpperCase() + value.slice(1), radio);
    }
    header.append(position);
    function setEntry(key, value) {
      if (!isRecord(current.entry)) current.entry = {};
      current.entry[key] = value;
    }
    number(header, "Entry amount", current.entry?.amount, value => setEntry("amount", value),
      {min: 0, path: "entry.amount"});
    const hasExit = element("input");
    hasExit.type = "checkbox";
    hasExit.checked = Boolean(current.exit);
    hasExit.dataset.exitToggle = "";
    hasExit.onchange = () => {
      if (hasExit.checked) current.exit = {when: defaultExpr("bool")};
      else delete current.exit;
      replaceTree();
      root.querySelector("[data-exit-toggle]").focus({preventScroll: true});
    };
    labelled(header, "Exit rule", hasExit);
    expression(body, current.entry?.when, "entry.when", "Entry condition", "bool", value => setEntry("when", value));
    if (current.exit) {
      expression(body, current.exit.when, "exit.when", "Exit condition", "bool", value => {
        if (!isRecord(current.exit)) current.exit = {};
        current.exit.when = value;
      });
    }
    root.replaceChildren(body);
  }

  function clearErrors() {
    for (const node of root.querySelectorAll("[data-rule-invalid]")) {
      delete node.dataset.ruleInvalid;
      node.removeAttribute("aria-invalid");
      node.removeAttribute("aria-describedby");
    }
    for (const error of root.querySelectorAll(".field-error")) error.remove();
  }

  function showErrors(errors) {
    clearErrors();
    const nodes = new Map(Array.from(root.querySelectorAll("[data-path]"), node => [node.dataset.path, node]));
    for (const {path, message} of errors) {
      let ancestor = path || "";
      while (ancestor && !nodes.has(ancestor)) {
        const parent = ancestor.replace(/(?:\.[^.[\]]+|\[\d+\]|^[^.]+)$/, "");
        ancestor = parent === ancestor ? "" : parent;
      }
      const node = nodes.get(ancestor) ?? root.querySelector(".rule-document");
      const error = element("span", message);
      error.id = prefix + "-error-" + ++errorId;
      error.className = "field-error";
      error.setAttribute("role", "alert");
      const controls = node.matches(".rule-field") ? node.querySelectorAll("input, select") :
        node.querySelectorAll(":scope > .rule-field > label > input, :scope > .rule-field > label > select," +
          " :scope > label > input, :scope > label > select");
      const target = node.matches(".rule-field") ? controls : [node, ...controls];
      for (const control of target) {
        control.dataset.ruleInvalid = "";
        control.setAttribute("aria-invalid", "true");
        control.setAttribute("aria-describedby", [control.getAttribute("aria-describedby"), error.id].filter(Boolean).join(" "));
      }
      node.append(error);
    }
  }

  function numberErrors() {
    return Array.from(root.querySelectorAll("[data-rule-number]")).flatMap(input => {
      const path = input.closest(".rule-field[data-path]").dataset.path;
      const value = input.valueAsNumber;
      const message = !Number.isFinite(value) ? "Enter a number." :
        input.step === "1" && !Number.isInteger(value) ? "Enter a whole number." :
        input.validity.rangeUnderflow ? "Enter a number of at least " + input.min + "." :
        input.validity.rangeOverflow ? "Enter a number of at most " + input.max + "." : null;
      return message ? [{path, message}] : [];
    });
  }

  function load(doc, {draft = false} = {}) {
    baseRevision = !draft && Number.isSafeInteger(doc?.revision) ? doc.revision : null;
    current = isRecord(doc) ? structuredClone(doc) : {
      schema, name: "CustomRule", revision: 1, position: "accumulate",
      entry: {amount: 100, when: defaultExpr("bool")},
    };
    render();
  }

  load();
  return {
    load, document: () => structuredClone(current), showErrors, clearErrors, numberErrors,
    onChange: handler => { callback = handler; },
  };
}
