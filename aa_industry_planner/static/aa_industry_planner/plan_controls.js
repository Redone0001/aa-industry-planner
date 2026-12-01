(() => {
  "use strict";
  document.querySelectorAll("[data-panel-cookie]").forEach(panel => {
    panel.addEventListener("toggle", () => {
      const secure = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = `${panel.dataset.panelCookie}=${panel.open ? "open" : "closed"}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
    });
  });
  const markActive = (buttons, active) => buttons.forEach(button => {
    const pressed = button === active;
    button.classList.toggle("active", pressed);
    button.setAttribute("aria-pressed", String(pressed));
  });
  let applyStepFilter = () => {};
  const sequence = document.querySelector("[data-step-sequence]");
  if (sequence) {
    const steps = [...sequence.querySelectorAll(".aip-step")];
    const buttons = [...sequence.querySelectorAll("[data-step-filter]")];
    const allSteps = buttons.find(button => button.dataset.stepFilter === "all");
    const count = sequence.querySelector("[data-step-filter-count]");
    const empty = sequence.querySelector("[data-step-filter-empty]");
    let activeFilter = allSteps;
    const filters = {
      all: () => true,
      remaining: step => step.dataset.retained !== "true" && Number(step.dataset.progress) < 100,
      ready: step => step.dataset.state === "ready",
      checked: step => step.classList.contains("is-reviewed"),
    };
    applyStepFilter = () => {
      const matches = filters[activeFilter.dataset.stepFilter];
      let shown = 0;
      steps.forEach(step => {
        step.hidden = !matches(step);
        if (!step.hidden) shown++;
        else if (step.contains(document.activeElement)) activeFilter.focus({preventScroll: true});
      });
      count.textContent = `${shown} of ${steps.length} steps · inputs first`;
      empty.hidden = !steps.length || shown > 0;
    };
    const selectFilter = button => {
      activeFilter = button;
      markActive(buttons, button);
      applyStepFilter();
    };
    const revealStep = hash => {
      const step = steps.find(item => `#${item.id}` === hash);
      if (step?.hidden) selectFilter(allSteps);
      if (step?.matches("[data-step-collapse]")) step.open = true;
      return step;
    };
    buttons.forEach(button => button.addEventListener("click", () => selectFilter(button)));
    sequence.querySelector("[data-step-filter-reset]").addEventListener("click", () => {
      selectFilter(allSteps);
      allSteps.focus();
    });
    document.addEventListener("click", event => {
      if (event.defaultPrevented || event.button > 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target.closest("a[href]");
      if (!link) return;
      const url = new URL(link.href, location.href);
      if (url.origin === location.origin && url.pathname === location.pathname && url.search === location.search) revealStep(url.hash);
    });
    window.addEventListener("hashchange", () => {
      const step = revealStep(location.hash);
      if (step) step.scrollIntoView({block: "start"});
    });
    sequence.querySelector("[data-step-filter-controls]").hidden = !steps.length;
    applyStepFilter();
    revealStep(location.hash);
  }
  const buyFilters = new WeakMap();
  const bindBuyFilters = controls => {
    const section = controls.closest("[data-buy-list]");
    const buttons = controls.querySelectorAll("[data-buy-filter]");
    const rows = [...section.querySelectorAll("[data-buy-row]")];
    const empty = section.querySelector("[data-buy-filter-empty]");
    const select = button => {
      markActive(buttons, button);
      buyFilters.set(section, button.dataset.buyFilter);
      const showAll = button.dataset.buyFilter === "all";
      rows.forEach(row => { row.hidden = !showAll && !row.dataset.buyLine; });
      empty.hidden = rows.some(row => !row.hidden);
    };
    buttons.forEach(button => button.addEventListener("click", () => select(button)));
    const previous = [...buttons].find(button => button.dataset.buyFilter === buyFilters.get(section));
    if (previous) select(previous);
    controls.hidden = false;
  };
  document.querySelectorAll("[data-buy-filter-controls]").forEach(bindBuyFilters);
  const feeBoxes = [...document.querySelectorAll("[data-fee]")];
  const positionFee = box => {
    const trigger = box.querySelector("button");
    const popup = box.querySelector(".aip-fee-popup");
    const rect = trigger.getBoundingClientRect();
    const left = rect.left >= popup.offsetWidth + 12 ? rect.left - popup.offsetWidth : Math.max(12, Math.min(rect.right - popup.offsetWidth, window.innerWidth - popup.offsetWidth - 12));
    popup.style.left = `${left}px`;
    popup.style.right = "auto";
    popup.style.top = `${Math.max(80, Math.min(rect.bottom, window.innerHeight - popup.offsetHeight - 12))}px`;
  };
  feeBoxes.forEach(box => {
    const trigger = box.querySelector("button");
    const show = () => { box.classList.remove("is-fee-dismissed"); positionFee(box); };
    box.addEventListener("mouseenter", show);
    box.addEventListener("click", event => { event.preventDefault(); event.stopPropagation(); });
    trigger.addEventListener("focus", show);
    trigger.addEventListener("click", event => { event.preventDefault(); event.stopPropagation(); show(); });
    box.addEventListener("keydown", event => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); box.classList.add("is-fee-dismissed"); }
    });
  });
  if (feeBoxes.length) {
    const reposition = () => feeBoxes.forEach(box => { if (box.matches(":hover, :focus-within")) positionFee(box); });
    window.addEventListener("resize", reposition);
    window.addEventListener("scroll", reposition, {passive: true, capture: true});
  }
  document.addEventListener("click", event => {
    document.querySelectorAll("[data-fee]").forEach(box => { if (!box.contains(event.target)) box.classList.add("is-fee-dismissed"); });
  });
  const reviewSaves = new Set();
  let reviewRevision = 0;
  document.addEventListener("change", async event => {
    const checkbox = event.target.closest('[data-checklist] input[name="checked"]');
    if (!checkbox) return;
    const form = checkbox.closest("form");
    const id = form.dataset.itemId;
    const feedback = form.querySelector('[role="status"]');
    const controls = [...document.querySelectorAll(`[data-checklist][data-item-id="${id}"] input[name="checked"]`)];
    const checked = checkbox.checked;
    const body = new FormData(form);
    controls.forEach(input => { input.disabled = true; });
    feedback.textContent = "Saving…";
    reviewRevision++;
    const save = (async () => {
      try {
        const response = await fetch(form.action, {method: "POST", body, headers: {Accept: "application/json"}});
        if (!response.ok) throw new Error("Save failed");
        const data = await response.json();
        controls.forEach(input => { input.checked = data.checked; });
        document.querySelectorAll(`[data-review-item="${id}"]`).forEach(item => item.classList.toggle("is-reviewed", data.checked));
        feedback.textContent = "Saved";
        applyStepFilter();
      } catch (_) {
        controls.forEach(input => { input.checked = !checked; });
        feedback.textContent = "Could not save. Try again.";
      } finally { controls.forEach(input => { input.disabled = false; }); }
    })();
    reviewSaves.add(save);
    await save;
    reviewSaves.delete(save);
  });
  document.querySelectorAll('[data-checklist-save]').forEach(button => { button.hidden = true; });
  document.querySelectorAll('[data-checklist]').forEach(form => form.addEventListener("click", event => event.stopPropagation()));
  document.querySelectorAll('[data-copy-name]').forEach(control => {
    const name = control.querySelector('[data-copy-name-text]');
    const status = control.querySelector('[data-copy-name-status]');
    control.querySelector('[data-copy-name-button]').addEventListener("click", async event => {
      event.preventDefault(); // Keep a production step from toggling when its name is copied.
      try {
        await navigator.clipboard.writeText(name.textContent);
        status.textContent = "Name copied.";
      } catch {
        window.getSelection().selectAllChildren(name);
        status.textContent = "Copy the selected name manually.";
      }
    });
  });
  document.querySelectorAll('[data-copy-skills]').forEach(control => {
    const text = control.querySelector('[data-copy-skills-text]');
    const status = control.querySelector('[data-copy-skills-status]');
    control.querySelector('[data-copy-skills-button]').addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text.value);
        text.hidden = true;
        status.textContent = "Skills copied.";
      } catch {
        text.hidden = false;
        text.focus(); text.select();
        status.textContent = "Copy the selected skills manually.";
      }
    });
  });
  const liveBuyLists = new WeakMap();
  const copying = new WeakSet();
  const buyCopyButton = (section, filter) => [...section.querySelectorAll('[data-copy-multibuy]')]
    .find(button => button.dataset.copyMultibuy === filter);
  const multibuyText = (section, filter, button) =>
    button?.dataset.copyText ?? [...section.querySelectorAll('[data-buy-line]')].filter(row => {
      if (filter === "unchecked") return !row.classList.contains("is-reviewed");
      return !filter || row.dataset.buyCategory === filter;
    }).map(row => row.dataset.buyLine).join("\n");
  const copyMultibuy = async button => {
    const section = button.closest('[data-buy-list]');
    const textarea = section.querySelector('[data-multibuy-text]');
    const status = section.querySelector('[data-copy-status]');
    const filter = button.dataset.copyMultibuy;
    const refresh = liveBuyLists.get(section);
    if (copying.has(section)) return;
    copying.add(section);
    try {
      let deferredCopy;
      let text;
      if (refresh) {
        status.textContent = "Checking latest quantities…";
        const latest = refresh().then(ok => ok ? multibuyText(section, filter, buyCopyButton(section, filter)) : null);
        if (typeof ClipboardItem === "function" && navigator.clipboard?.write) {
          // Some browsers require clipboard access to begin in the click handler.
          const data = latest.then(value => {
            if (!value) throw new Error("No current items to copy");
            return new Blob([value], {type: "text/plain"});
          });
          data.catch(() => {});
          deferredCopy = (async () => navigator.clipboard.write([new ClipboardItem({"text/plain": data})]))();
          deferredCopy.catch(() => {});
        }
        text = await latest;
        if (text === null) { status.textContent = "Could not check the latest quantities. Try again."; return; }
      } else {
        text = multibuyText(section, filter, button);
      }
      if (!text) { status.textContent = "No items to copy."; return; }
      try {
        if (deferredCopy) await deferredCopy;
        else await navigator.clipboard.writeText(text);
        const count = text.split("\n").length;
        status.textContent = `Copied ${count} item${count === 1 ? "" : "s"}. Paste into EVE Multibuy.`;
      } catch (_) {
        textarea.value = text;
        textarea.closest('details').open = true;
        textarea.focus(); textarea.select();
        status.textContent = "Clipboard unavailable. Select and copy the multibuy text below.";
      }
    } finally {
      copying.delete(section);
    }
  };
  const bindMultibuy = button => button.addEventListener("click", () => copyMultibuy(button));
  document.querySelectorAll('[data-copy-multibuy]').forEach(bindMultibuy);

  document.querySelectorAll('[data-buy-list-url]').forEach(section => {
    const content = section.querySelector('[data-buy-list-content]');
    const status = section.querySelector('[data-buy-sync-status]');
    const textarea = section.querySelector('[data-multibuy-text]');
    let etag = "";
    let inFlight;
    const refresh = () => {
      if (inFlight) return inFlight;
      if (reviewSaves.size) return Promise.resolve(false);
      const revision = reviewRevision;
      const headers = {Accept: "application/json"};
      if (etag) headers['If-None-Match'] = etag;
      const options = {headers, cache: "no-store"};
      if (typeof AbortSignal !== "undefined" && AbortSignal.timeout) options.signal = AbortSignal.timeout(10000);
      inFlight = (async () => {
        try {
          const response = await fetch(section.dataset.buyListUrl, options);
          if (reviewSaves.size || reviewRevision !== revision) return false;
          if (response.status === 304) { status.hidden = true; return true; }
          if (!response.ok) throw new Error("Refresh failed");
          const data = await response.json();
          if (reviewSaves.size || reviewRevision !== revision) return false;
          const focused = document.activeElement;
          const focusedControl = content.contains(focused) ? focused : null;
          const focusMode = focusedControl?.dataset.copyMultibuy;
          const focusFilter = focusedControl?.dataset.buyFilter;
          const itemId = focusedControl?.closest('[data-checklist]')?.dataset.itemId;
          content.innerHTML = data.html;
          textarea.value = data.multibuy;
          content.querySelectorAll('[data-buy-filter-controls]').forEach(bindBuyFilters);
          content.querySelectorAll('[data-copy-multibuy]').forEach(bindMultibuy);
          content.querySelectorAll('[data-checklist-save]').forEach(button => { button.hidden = true; });
          if (focusMode !== undefined) buyCopyButton(section, focusMode)?.focus({preventScroll: true});
          if (focusFilter) content.querySelector(`[data-buy-filter="${focusFilter}"]`)?.focus({preventScroll: true});
          if (itemId) content.querySelector(`[data-checklist][data-item-id="${itemId}"] input`)?.focus({preventScroll: true});
          etag = response.headers.get('ETag') || "";
          status.hidden = true;
          return true;
        } catch (_) {
          status.textContent = "Buy quantities could not be updated. Showing the last loaded list.";
          status.hidden = false;
          return false;
        }
      })().finally(() => { inFlight = null; });
      return inFlight;
    };
    liveBuyLists.set(section, async () => {
      await Promise.all(reviewSaves);
      if (inFlight) await inFlight;
      return refresh();
    });
    const poll = () => { if (!document.hidden) return refresh(); };
    window.setInterval(poll, 30000);
    window.addEventListener("focus", poll);
    document.addEventListener("visibilitychange", poll);
  });
})();
