/* Static A0 session entry and local Vault viewer. */
(() => {
  "use strict";
  if (!/^\/(lms|raven)(\/|$)/.test(window.location.pathname)) return;
  if (window.__ravenAssistantA0Loaded === true) return;
  window.__ravenAssistantA0Loaded = true;
  const methods = new Set(["lms_entry.open_assistant", "library_actions.library_tree",
    "library_actions.save_library_selection", "vault.view_answer", "personal_entry.new_conversation", "personal_entry.list_conversations"]);
  const rpc = async (method, args = {}) => {
    const token = window.csrf_token;
    if (!methods.has(method) || typeof token !== "string" || !token || token.length > 512 || /[\r\n]/.test(token)) {
      throw new Error("Assistant unavailable");
    }
    const response = await window.fetch(`/api/method/raven_chat_bridge.${method}`, {
      method: "POST", credentials: "same-origin", mode: "same-origin", redirect: "error", headers: {
        "Content-Type": "application/json", "Accept": "application/json", "X-Frappe-CSRF-Token": token,
      }, body: JSON.stringify(args),
    });
    if (!response.ok) throw new Error("Assistant unavailable");
    const payload = await response.json();
    if (!payload || typeof payload !== "object" || !("message" in payload)) throw new Error("Assistant unavailable");
    return payload.message;
  };
  const nativePath = (path) => typeof path === "string" && /^\/raven\/dm-channel\/[A-Za-z0-9._%:-]+(?:\/thread\/[A-Za-z0-9._%:-]+)?$/.test(path);
  const personalPanel = async (binding, status) => {
    const owner = binding.owner;
    if (!owner || typeof owner.assistant_id !== "string" || !nativePath(binding.raven_path)) throw new Error("Assistant unavailable");
    const dialog = document.createElement("dialog");
    dialog.setAttribute("aria-label", "محادثات المساعد الشخصي");
    const title = document.createElement("h2"); title.textContent = binding.display_name;
    const list = document.createElement("section");
    const add = document.createElement("button"); add.type = "button"; add.textContent = "محادثة جديدة";
    const close = document.createElement("button"); close.type = "button"; close.textContent = "إغلاق";
    close.addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => dialog.remove());
    const show = (item) => {
      if (!item || !item.conversation || !nativePath(item.raven_path)) throw new Error("Assistant unavailable");
      const row = document.createElement("section");
      const visit = document.createElement("button"); visit.type = "button"; visit.textContent = "فتح المحادثة";
      visit.addEventListener("click", () => window.location.assign(item.raven_path));
      const materials = document.createElement("button"); materials.type = "button"; materials.textContent = "مواد المحادثة";
      materials.disabled = true; materials.textContent = "المواد غير متاحة بعد";
      row.append(visit, materials); list.append(row);
    };
    let requestId = null;
    add.addEventListener("click", async () => {
      add.disabled = true;
      try {
        if (!requestId) requestId = window.crypto.randomUUID();
        const item = await rpc("personal_entry.new_conversation", {assistant_id: owner.assistant_id, request_id: requestId});
        show(item); requestId = null;
      } catch { status.textContent = "Assistant unavailable."; }
      finally { add.disabled = false; }
    });
    const history = await rpc("personal_entry.list_conversations", {assistant_id: owner.assistant_id, limit: 20});
    for (const item of history.items) show(item);
    const notice = document.createElement("p"); notice.textContent = "خدمة الإجابة غير مفعلة بعد.";
    dialog.append(title, add, list, notice, close); document.body.append(dialog); dialog.showModal();
  };
  const start = () => {
    const status = document.createElement("output");
    status.setAttribute("aria-live", "polite");
    const open = document.createElement("button");
    open.type = "button";
    open.textContent = "University assistant";
    open.addEventListener("click", async () => {
      open.disabled = true;
      try {
        const binding = await rpc("lms_entry.open_assistant");
        if (!/^\/raven\/dm-channel\//.test(binding?.raven_path || "")) return;
        if (binding.personal === true) { await personalPanel(binding, status); return; }
        const tree = await rpc("library_actions.library_tree", {channel_id: binding.parent_channel_id});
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
            window.location.assign(binding.raven_path);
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
    document.body.append(open, status);
    window.frappe?.realtime?.on("assistant_status", (event) => {
      if (["accepted", "deferred", "failed", "ready", "expired", "cancelled"].includes(event.status)) {
        status.textContent = `Assistant: ${event.status}`;
      }
    });
    const cardId = (value) => {
      try {
        const card = JSON.parse(value);
        const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[1-5][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
        if (Object.keys(card).sort().join(",") !== "answer_id,job_id,status,type" ||
            card.type !== "assistant_answer_reference" || card.status !== "ready" ||
            !uuid.test(card.answer_id) || !uuid.test(card.job_id)) return null;
        return card.answer_id;
      } catch { return null; }
    };
    const markCards = (root) => {
      const cards = root.matches?.("p") ? [root] : root.querySelectorAll?.("p") || [];
      for (const card of cards) {
        if (!cardId(card.textContent.trim())) continue;
        card.tabIndex = 0;
        card.setAttribute("role", "button");
        card.setAttribute("aria-label", "View assistant answer");
      }
    };
    markCards(document.body);
    new MutationObserver((records) => {
      for (const record of records) {
        markCards(record.target);
        for (const node of record.addedNodes) markCards(node);
      }
    }).observe(document.body, {childList: true, subtree: true});
    const view = async (event) => {
      if (event.type === "keydown" && !["Enter", " "].includes(event.key)) return;
      const element = event.target.closest?.("p");
      const answerId = cardId(element?.textContent.trim());
      if (!answerId) return;
      event.preventDefault();
      const dialog = document.createElement("dialog");
      dialog.setAttribute("aria-label", "Assistant answer");
      dialog.dataset.assistantViewer = "true";
      const answer = document.createElement("pre");
      answer.style.whiteSpace = "pre-wrap";
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "Close";
      close.addEventListener("click", () => dialog.close());
      dialog.append(answer, close);
      dialog.addEventListener("close", () => { answer.textContent = ""; dialog.remove(); });
      try {
        const result = await rpc("vault.view_answer", {vault_id: answerId});
        answer.textContent = result.answer;
        document.body.append(dialog);
        dialog.showModal();
      } catch { status.textContent = "Assistant answer unavailable."; }
    };
    window.addEventListener("pagehide", () => {
      for (const dialog of document.querySelectorAll('dialog[data-assistant-viewer="true"]')) dialog.close();
    });
    document.addEventListener("click", view);
    document.addEventListener("keydown", view);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, {once: true});
  else start();
})();
