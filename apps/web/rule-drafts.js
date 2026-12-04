export function setupRuleDrafts({request, current, apply}) {
  const panel = document.getElementById("rule-draft-panel");
  const input = document.getElementById("rule-draft-prompt");
  const submit = document.getElementById("rule-draft-submit");
  const status = document.getElementById("rule-draft-status");
  const notes = document.getElementById("rule-draft-notes");
  let pending;
  let available = true;
  panel.hidden = false;

  function update() {
    submit.disabled = Boolean(pending) || !input.value.trim() || current() === null;
  }

  function reset() {
    pending?.abort();
    pending = undefined;
    status.textContent = "";
    notes.replaceChildren();
    update();
  }

  function showNotes(items) {
    for (const text of items) {
      const row = document.createElement("li");
      row.textContent = text;
      notes.append(row);
    }
  }

  function showDraftNotes(result) {
    showNotes((result.assumptions ?? []).map(item => "Assumption: " + item));
    showNotes((result.questions ?? []).map(item => "Question: " + item));
  }

  input.addEventListener("input", update);
  submit.addEventListener("click", async () => {
    const original = current();
    const prompt = input.value.trim();
    if (!available || pending || original === null || !prompt) return;
    const controller = new AbortController();
    pending = controller;
    update();
    notes.replaceChildren();
    status.textContent = "Generating draft…";
    try {
      const result = await request("/v1/rule-drafts", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({request: prompt}),
        signal: controller.signal,
      });
      if (pending !== controller) return;
      if (current() !== original || input.value.trim() !== prompt) {
        status.textContent = "Your inputs changed. Generate again to get a new draft.";
      } else if (result.document) {
        apply(result);
        status.textContent = "Unsubmitted draft. Review and edit before starting a backtest.";
        showDraftNotes(result);
      } else if (result.questions?.length) {
        status.textContent = "The provider needs more information. Your rule is unchanged.";
        showDraftNotes(result);
      } else {
        status.textContent = result.diagnostics?.[0]?.message ?? "No draft was returned.";
        showDraftNotes(result);
      }
    } catch (error) {
      if (pending !== controller) return;
      if (error.status === 404) {
        available = false;
        panel.hidden = true;
      } else {
        status.textContent = error.message;
      }
    } finally {
      if (pending === controller) {
        pending = undefined;
        update();
      }
    }
  });

  update();
  return {update, reset};
}
