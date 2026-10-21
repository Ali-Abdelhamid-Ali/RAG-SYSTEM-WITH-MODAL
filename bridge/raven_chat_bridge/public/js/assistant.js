/* Native session entry, metadata-only question cards and fresh Vault reads. */
(() => {
  "use strict";
  if (!/^\/(lms|raven)(\/|$)/.test(window.location.pathname)) return;
  const rpc = async (method, args = {}) => (await frappe.call({
    method: `raven_chat_bridge.${method}`, type: "POST", args,
  })).message;
  const start = () => {
    if (!window.frappe || !frappe.session?.user || frappe.session.user === "Guest") return;
    const owner = frappe.session.user;
    const warning = "إجابة عامة غير مستندة إلى مواد الجامعة";
    const labels = {warming: "جارٍ تجهيز الخدمة", received: "تم استلام السؤال", searching: "جارٍ البحث في المصادر", generating: "جارٍ التوليد",
      deferred: "المساعد غير متاح مؤقتًا", ready: "الإجابة جاهزة", refused: "تعذّرت الإجابة"};
    const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[1-5][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
    const opaque = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
    const cardKey = (card) => `${card.job_id}:${card.source_revision}`;
    const route = () => {
      const match = /^\/raven\/dm-channel\/([^/]+)\/?$/.exec(window.location.pathname);
      try { return match ? decodeURIComponent(match[1]) : null; } catch { return null; }
    };
    const sameSession = () => frappe.session?.user === owner && owner !== "Guest";
    const latest = new Map(), revisions = new Map(), cards = new Map(), metadata = new WeakMap();
    let channel = null, requested = undefined, epoch = 0;
    const status = document.createElement("output");
    status.setAttribute("aria-live", "polite");
    const displayLabel = document.createElement("span");
    displayLabel.dataset.assistantLabel = "true";
    const open = document.createElement("button");
    open.type = "button";
    open.textContent = "University assistant";
    open.addEventListener("click", async () => {
      open.disabled = true;
      try {
        const binding = await rpc("lms_entry.open_assistant");
        if (!sameSession() || !/^\/raven\/dm-channel\//.test(binding?.raven_path || "")) return;
        const tree = await rpc("library_actions.library_tree", {channel_id: binding.parent_channel_id});
        if (!sameSession()) return;
        const dialog = document.createElement("dialog");
        dialog.setAttribute("aria-label", "Choose an assistant course");
        const label = document.createElement("label");
        label.textContent = "Course ";
        const select = document.createElement("select");
        for (const course of tree.courses) {
          const option = document.createElement("option");
          option.value = course.course_id;
          option.textContent = course.course_id;
          select.append(option);
        }
        label.append(select);
        const go = document.createElement("button");
        go.type = "button";
        go.textContent = "Open assistant";
        go.disabled = select.options.length === 0;
        go.addEventListener("click", async () => {
          go.disabled = true;
          try {
            await rpc("library_actions.save_library_selection", {channel_id: binding.parent_channel_id, course_id: select.value});
            if (sameSession()) window.location.assign(binding.raven_path);
          } catch { status.textContent = "Assistant unavailable."; go.disabled = false; }
        });
        const close = document.createElement("button");
        close.type = "button";
        close.textContent = "Close";
        close.addEventListener("click", () => dialog.close());
        dialog.append(label, go, close);
        dialog.addEventListener("close", () => dialog.remove());
        document.body.append(dialog);
        dialog.showModal();
      } catch { status.textContent = "Assistant unavailable."; }
      finally { open.disabled = false; }
    });
    document.body.append(open, displayLabel, status);
    let wakeTimer = null, lastWake = 0;
    document.addEventListener("input", (event) => {
      if (!sameSession() || !channel || route() !== channel || !event.isTrusted ||
          !event.target.matches?.('textarea, [contenteditable="true"], input[type="text"]')) return;
      if (wakeTimer !== null || Date.now() - lastWake < 600000) return;
      wakeTimer = setTimeout(() => {
        wakeTimer = null;
        if (!sameSession() || !channel || route() !== channel || Date.now() - lastWake < 600000) return;
        lastWake = Date.now();
        // Intent only: never read value, textContent, key, or clipboard.
        void rpc("lms_entry.open_assistant").catch(() => {});
      }, 400);
    });
    const closeViewers = () => {
      for (const dialog of document.querySelectorAll('dialog[data-assistant-viewer="true"]')) dialog.close();
    };
    const validEvent = (value) => value && typeof value === "object" &&
      Object.keys(value).sort().join(",") === "answer_id,answer_mode,card_id,channel_id,job_id,sequence,source_id,source_revision,status" &&
      uuid.test(value.job_id) && opaque.test(value.channel_id) && opaque.test(value.source_id) &&
      /^[a-f0-9]{64}$/.test(value.card_id) && Number.isSafeInteger(value.source_revision) && value.source_revision > 0 &&
      Number.isSafeInteger(value.sequence) && value.sequence > 0 && Object.hasOwn(labels, value.status) &&
      ["grounded", "general"].includes(value.answer_mode) &&
      (value.status === "ready" ? uuid.test(value.answer_id) : value.answer_id === null);
    const render = (element, value) => {
      metadata.set(element, value);
      const text = `${labels[value.status]}${value.answer_mode === "general" ? ` — ${warning}` : ""}`;
      if (element.textContent !== text) element.textContent = text;
      element.setAttribute("aria-live", "polite");
      element.tabIndex = value.status === "ready" ? 0 : -1;
      element.setAttribute("role", value.status === "ready" ? "button" : "status");
      element.setAttribute("aria-label", text);
    };
    const accept = (value) => {
      if (!sameSession() || route() !== channel || !channel || !validEvent(value) || value.channel_id !== channel) return;
      const revision = revisions.get(value.source_id) || 0;
      if (value.source_revision < revision) return;
      const key = cardKey(value), previous = latest.get(key);
      if (previous && (value.sequence <= previous.sequence || ["ready", "refused"].includes(previous.status))) return;
      if (previous?.status === "generating" && ["received", "searching", "warming"].includes(value.status)) return;
      if (previous?.status === "searching" && value.status === "received") return;
      revisions.set(value.source_id, value.source_revision);
      latest.set(key, value);
      for (const element of cards.get(key) || []) render(element, value);
    };
    const parseCard = (value) => {
      try {
        const card = JSON.parse(value);
        if (Object.keys(card).sort().join(",") === "answer_id,job_id,status,type" &&
            card.type === "assistant_answer_reference" && card.status === "ready" &&
            uuid.test(card.answer_id) && uuid.test(card.job_id)) return card; // Historical grounded card.
        const {type, warning: notice, ...event} = card;
        if (type !== "assistant_question_reference" || !validEvent(event) ||
            (event.answer_mode === "general" ? notice !== warning : notice !== undefined)) return null;
        return event;
      } catch { return null; }
    };
    const markCards = (root) => {
      if (!sameSession() || !channel || route() !== channel) return;
      const elements = root.matches?.("p") ? [root] : root.querySelectorAll?.("p") || [];
      for (const element of elements) {
        const card = metadata.get(element) || parseCard(element.textContent.trim());
        if (!card) continue;
        if (card.type === "assistant_answer_reference") {
          const trusted = [...latest.values()].find(item => item.job_id === card.job_id &&
            item.answer_id === card.answer_id && item.status === "ready");
          if (trusted) {
            const key = cardKey(trusted);
            if (!cards.has(key)) cards.set(key, new Set());
            cards.get(key).add(element);
            render(element, trusted);
          } else {
            metadata.set(element, card);
            element.tabIndex = 0;
            element.setAttribute("role", "button");
            element.setAttribute("aria-label", "View assistant answer");
          }
          continue;
        }
        if (card.channel_id !== channel) continue;
        const key = cardKey(card), trusted = latest.get(key);
        if (!trusted || trusted.source_revision < (revisions.get(card.source_id) || 0) ||
            trusted.source_id !== card.source_id || trusted.card_id !== card.card_id) continue;
        if (!cards.has(key)) cards.set(key, new Set());
        cards.get(key).add(element);
        render(element, trusted);
      }
    };
    const refresh = async (force = false) => {
      const current = sameSession() ? route() : null;
      if (!force && current === requested) return;
      requested = current;
      const ticket = ++epoch;
      channel = null;
      latest.clear(); revisions.clear(); cards.clear();
      displayLabel.textContent = "";
      closeViewers();
      if (!current) return;
      try {
        const result = await rpc("library_actions.library_tree", {channel_id: current});
        if (ticket !== epoch || !sameSession() || route() !== current || result.channel_id !== current) return;
        channel = current;
        displayLabel.textContent = result.display_label;
        for (const item of result.statuses || []) accept(item);
        markCards(document.body);
      } catch { /* Ordinary DMs never acquire an assistant label or listeners. */ }
    };
    frappe.realtime?.on("assistant_status", (event) => {
      if (!sameSession() || route() !== requested) { void refresh(); return; }
      accept(event);
      markCards(document.body);
    });
    // Frappe's native socket owns reconnect; no second socket or relay.
    const connection = frappe.realtime?.socket || frappe.realtime;
    connection?.on("connect", () => { void refresh(true); });
    new MutationObserver((records) => {
      void refresh();
      for (const record of records) {
        markCards(record.target);
        for (const node of record.addedNodes) markCards(node);
      }
    }).observe(document.body, {childList: true, subtree: true});
    const view = async (event) => {
      if (event.type === "keydown" && !["Enter", " "].includes(event.key)) return;
      const element = event.target.closest?.("p"), card = metadata.get(element);
      if (!sameSession() || !channel || route() !== channel || card?.status !== "ready") return;
      if (card.source_revision && card.source_revision < (revisions.get(card.source_id) || 0)) return;
      event.preventDefault();
      const ticket = epoch;
      const dialog = document.createElement("dialog");
      dialog.setAttribute("aria-label", "Assistant answer");
      dialog.dataset.assistantViewer = "true";
      const notice = document.createElement("p"), answer = document.createElement("pre");
      answer.style.whiteSpace = "pre-wrap";
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "Close";
      close.addEventListener("click", () => dialog.close());
      dialog.append(notice, answer, close);
      dialog.addEventListener("close", () => { answer.textContent = ""; dialog.remove(); });
      try {
        const result = await rpc("vault.view_answer", {vault_id: card.answer_id});
        if (ticket !== epoch || !sameSession() || route() !== channel) return;
        if (result.answer_mode === "general") notice.textContent = warning;
        answer.textContent = result.answer;
        document.body.append(dialog);
        dialog.showModal();
      } catch { status.textContent = "Assistant answer unavailable."; }
    };
    window.addEventListener("pagehide", () => { ++epoch; channel = null; closeViewers(); });
    window.addEventListener("popstate", () => { void refresh(); });
    document.addEventListener("click", view);
    document.addEventListener("keydown", view);
    void refresh();
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, {once: true});
  else start();
})();
