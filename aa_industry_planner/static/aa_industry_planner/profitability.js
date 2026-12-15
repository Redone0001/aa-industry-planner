(() => {
  function openItem(hash) {
    if (!hash.startsWith("#audit-item-")) return;
    const item = document.getElementById(hash.slice(1));
    if (item) item.open = true;
  }

  openItem(window.location.hash);
  window.addEventListener("hashchange", () => openItem(window.location.hash));

  const form = document.querySelector("[data-profitability-form]");
  if (!form) return;

  const groups = form.querySelectorAll("[data-price-kind]");
  const charges = form.querySelector("[data-audit-charges]");
  const template = form.querySelector("[data-charge-template]");
  const dirty = form.querySelector("[data-audit-dirty]");
  const compactISK = new Intl.NumberFormat("en-US", {notation: "compact", maximumFractionDigits: 2});
  const smallISK = new Intl.NumberFormat("en-US", {maximumFractionDigits: 8});

  function showAmount(input) {
    const preview = input.closest("[data-isk-field]").querySelector("[data-isk-preview]");
    const raw = input.value.trim();
    const value = Number(raw);
    const valid = /^\+?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(raw) && Number.isFinite(value);
    const formatter = value >= 1000 ? compactISK : smallISK;
    preview.textContent = valid ? `${formatter.format(value)} ISK` : "";
    preview.hidden = !valid;
  }

  function setMode(group, mode) {
    group.dataset.mode = mode;
    const selected = mode || group.dataset.defaultMode;
    for (const button of group.querySelectorAll("[data-price-mode]")) {
      const option = button.dataset.priceMode;
      if (option) {
        button.setAttribute("aria-pressed", String(!button.disabled && option === selected));
      } else {
        button.hidden = !mode;
      }
    }
    const input = group.querySelector("[data-manual-price]");
    if (mode !== "manual") input.value = "";
    showAmount(input);
  }

  function addCharge(values = {}) {
    charges.append(template.content.cloneNode(true));
    const row = charges.lastElementChild;
    row.querySelector("[data-charge-item]").value = values.item ?? "";
    row.querySelector("[data-charge-description]").value = values.description ?? "";
    row.querySelector("[data-charge-amount]").value = values.amount ?? "";
    return row;
  }

  function restoreDraft() {
    const raw = JSON.parse(document.getElementById("profitability-draft").textContent);
    if (!raw) return;
    let draft;
    try {
      draft = JSON.parse(raw);
    } catch {
      return;
    }
    if (!draft || typeof draft !== "object") return;
    for (const group of groups) {
      const prices = group.dataset.priceKind === "sale" ? draft.sales : draft.prices;
      const choice = prices?.[group.dataset.item];
      if (choice === undefined) setMode(group, "");
      if (!Array.isArray(choice)) continue;
      const [mode, amount] = choice;
      if (!["manual", "buy", "sell", "split"].includes(mode)) continue;
      setMode(group, mode);
      if (mode === "manual") group.querySelector("[data-manual-price]").value = amount ?? "";
      const item = group.closest("details");
      if (item) item.open = true;
    }
    if (Array.isArray(draft.charges)) {
      charges.replaceChildren();
      for (const charge of draft.charges.slice(0, 200)) {
        if (charge && typeof charge === "object") addCharge(charge);
      }
    }
  }

  restoreDraft();
  for (const group of groups) setMode(group, group.dataset.mode);
  for (const input of charges.querySelectorAll("[data-isk-input]")) showAmount(input);
  form.querySelector("[data-add-charge]").hidden = false;
  for (const button of form.querySelectorAll("button[type=submit]")) button.disabled = false;

  form.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-price-mode")) {
      const group = button.closest("[data-price-kind]");
      setMode(group, button.dataset.priceMode);
      if (!button.dataset.priceMode) group.querySelector("[data-manual-price]").focus();
    } else if (button.hasAttribute("data-add-charge")) {
      addCharge().querySelector("[data-charge-description]").focus();
    } else if (button.hasAttribute("data-remove-charge")) {
      button.closest("[data-charge]").remove();
      form.querySelector("[data-add-charge]").focus();
    } else {
      return;
    }
    dirty.hidden = false;
  });

  form.addEventListener("input", event => {
    const input = event.target;
    if (input.hasAttribute("data-manual-price")) {
      setMode(input.closest("[data-price-kind]"), input.value.trim() ? "manual" : "");
    } else {
      if (!input.closest("[data-charge]")) return;
      if (input.hasAttribute("data-isk-input")) showAmount(input);
    }
    dirty.hidden = false;
  });

  form.addEventListener("submit", () => {
    const adjustments = {prices: {}, sales: {}, charges: []};
    for (const group of groups) {
      const {mode, item, priceKind} = group.dataset;
      if (!mode) continue;
      const list = priceKind === "sale" ? adjustments.sales : adjustments.prices;
      const amount = group.querySelector("[data-manual-price]").value.trim();
      list[item] = [mode, mode === "manual" ? amount : null];
    }
    for (const row of charges.querySelectorAll("[data-charge]")) {
      const item = row.querySelector("[data-charge-item]").value;
      const description = row.querySelector("[data-charge-description]").value.trim();
      const amount = row.querySelector("[data-charge-amount]").value.trim();
      if (item || description || amount) adjustments.charges.push({item, description, amount});
    }
    form.querySelector("[data-audit-adjustments]").value = JSON.stringify(adjustments);
  });
})();
