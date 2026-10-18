/* Native Raven integration seam. External assistant is the sole token issuer. */
(function (root) {
  "use strict";
  function createRouteScope(options) {
    const threads = new Set(options.thread ? [options.thread] : []);
    const attempts = new Set();
    let parentConfirmed = false, generation = 0, probe = null;
    function candidate() {
      const match = /^\/raven\/dm-channel\/([^/]+)(?:\/thread\/([^/]+))?\/?$/.exec(options.path());
      if (!match) return null;
      try {
        const parent = decodeURIComponent(match[1]);
        const thread = match[2] === undefined ? null : decodeURIComponent(match[2]);
        const valid = id => typeof id === "string" && id.length > 0 && id.length <= 255 && id.trim() === id && !/[\x00-\x1f\x7f/?#\\%]/.test(id);
        if (!valid(parent) || (thread !== null && !valid(thread)) || parent !== options.parent) return null;
        return { parent, thread };
      } catch (_) { return null; }
    }
    function active() { const route = candidate(); return Boolean(route && (route.thread === null || threads.has(route.thread))); }
    return Object.freeze({
      active,
      credentialsActive() { return active() || Boolean(probe && candidate() && probe.path === options.path()); },
      thread() { const route = candidate(); return active() && route ? route.thread : null; },
      accept(context) {
        if (context.parent_channel !== options.parent) { parentConfirmed = false; threads.clear(); throw new Error("native_binding_mismatch"); }
        parentConfirmed = true;
        threads.clear();
        for (const thread of context.thread_channels) threads.add(thread);
      },
      beginProbe() {
        const route = candidate();
        if (!parentConfirmed || !route || route.thread === null || threads.has(route.thread) || probe || attempts.size >= 64) return null;
        const key = JSON.stringify([generation, route.parent, route.thread]);
        if (attempts.has(key)) return null;
        attempts.add(key); probe = { key, path: options.path() }; return probe;
      },
      endProbe(token) { if (probe === token) probe = null; },
      forget() { generation += 1; parentConfirmed = false; probe = null; threads.clear(); attempts.clear(); }
    });
  }
  function createBrowserAdapter(options) {
    const fetcher = options.fetch;
    const prefix = options.prefix || "/assistant-api";
    if (!/^\/[a-z0-9][a-z0-9-]{0,47}$/.test(prefix)) throw new Error("invalid_prefix");
    const now = options.now || Date.now;
    const emit = options.emit || function () {};
    let access = null, expires = 0, csrf = null, flight = null, epoch = 0, blocked = false;
    function clear() { access = null; expires = 0; csrf = null; }
    function active() { return !options.active || options.active(); }
    function assertActive() { if (!active()) throw new Error("assistant_inactive"); }
    function required(reason) { if (active()) emit("raven-bridge:auth-required", { reason: reason || "request_failed" }); }
    async function request(path, init) {
      assertActive();
      const response = await fetcher(prefix + path, Object.assign({ credentials: "same-origin", cache: "no-store", redirect: "error", referrerPolicy: "same-origin" }, init));
      if (!response.ok) { const error = new Error("assistant_request_failed"); error.status = response.status; throw error; }
      return response.json();
    }
    async function session(generation = epoch) {
      const result = await request("/auth/session", { method: "GET" });
      if (generation !== epoch || !active()) throw new Error("session_changed");
      if (result && result.authenticated === false && result.csrf_token === null) {
        clear(); required("missing_session"); throw new Error("authentication_required");
      }
      if (!result || result.authenticated !== true || typeof result.csrf_token !== "string" || !result.csrf_token) {
        clear(); required(); throw new Error("authentication_required");
      }
      csrf = result.csrf_token;
    }
    function tokenEnvelope(result, generation) {
      if (generation !== epoch || blocked || !active()) throw new Error("session_changed");
      if (!result || typeof result.access_token !== "string" || !result.access_token || result.token_type !== "Bearer" || (!Number.isInteger(result.expires_in) || result.expires_in < 1 || result.expires_in > 120)) {
        clear(); throw new Error("invalid_token_response");
      }
      access = result.access_token; expires = now() + result.expires_in * 1000 - Math.min(5000, result.expires_in * 250);
    }
    async function exchange(refresh) {
      assertActive();
      if (blocked) throw new Error("authentication_required");
      if (flight) return flight;
      const generation = epoch;
      const operation = (async function () {
        try {
          await session();
          if (generation !== epoch || blocked || !active()) throw new Error("session_changed");
          const result = await request(refresh ? "/auth/refresh" : "/auth/session", {
            method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: "{}"
          });
          tokenEnvelope(result, generation);
        } catch (error) { if (generation === epoch) { clear(); required(); } throw error; }
      })();
      flight = operation;
      try { await operation; } finally { if (flight === operation) flight = null; }
    }
    function contextData(value) {
      if (!value || value.schema_version !== 1 || Object.keys(value).sort().join(",") !== "parent_channel,schema_version,thread_channels" || typeof value.parent_channel !== "string" || !value.parent_channel || value.parent_channel.length > 255 || value.parent_channel.trim() !== value.parent_channel || /[\u0000-\u001f\u007f]/.test(value.parent_channel) || !Array.isArray(value.thread_channels) || value.thread_channels.length > 64 || new Set(value.thread_channels).size !== value.thread_channels.length || value.thread_channels.some(id => typeof id !== "string" || !id || id.length > 255 || id.trim() !== id || /[\u0000-\u001f\u007f]/.test(id))) throw new Error("invalid_context_response");
      const context = Object.freeze({ schema_version: 1, parent_channel: value.parent_channel, thread_channels: Object.freeze(value.thread_channels.slice()) });
      if (options.acceptContext) options.acceptContext(context);
      return context;
    }
    async function authorized(path, init, retried) {
      assertActive();
      if (blocked) throw new Error("authentication_required");
      if (!access || now() >= expires) await exchange(Boolean(access));
      const generation = epoch;
      const sentAccess = access;
      try {
        const result = await request(path, Object.assign({}, init, { credentials: "omit", headers: Object.assign({}, init.headers, { Authorization: "Bearer " + access }) }));
        if (generation !== epoch || blocked || !active()) throw new Error("session_changed");
        return result;
      } catch (error) {
        if (error.status === 401 && !retried && generation === epoch && !blocked) {
          if (access === sentAccess) await exchange(true);
          return authorized(path, init, true);
        }
        throw error;
      }
    }
    function libraryRequest(path, body) {
      if (options.businessActive && !options.businessActive()) return Promise.reject(new Error("assistant_inactive"));
      return authorized("/v1/library/" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    }
    return Object.freeze({
      async initialize() {
        try { const context = contextData(await authorized("/v1/context", { method: "GET" })); if (options.businessActive && !options.businessActive()) return null; emit("raven-bridge:ready", { context }); return context; }
        catch (_) { return null; }
      },
      deactivate() { epoch += 1; clear(); flight = null; },
      start() {
        assertActive();
        const thread = options.intent ? options.intent() : null;
        if (thread !== null && (typeof thread !== "string" || !thread || thread.length > 255 || thread.trim() !== thread || /[\x00-\x1f\x7f/?#\\]/.test(thread))) throw new Error("invalid_thread_intent");
        blocked = false; clear(); epoch += 1;
        options.navigate(prefix + "/auth/start" + (thread === null ? "" : "?thread=" + encodeURIComponent(thread)));
      },
      async context() { return contextData(await authorized("/v1/context", { method: "GET" })); },
      status(jobId) {
        if (options.businessActive && !options.businessActive()) return Promise.reject(new Error("assistant_inactive"));
        if (typeof jobId !== "string" || !jobId || jobId.length > 255 || jobId.trim() !== jobId || /[\x00-\x1f\x7f]/.test(jobId)) return Promise.reject(new Error("invalid_job_id"));
        return authorized("/v1/jobs/status", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_id: jobId }) });
      },
      submit(source) {
        if (options.businessActive && !options.businessActive()) return Promise.reject(new Error("assistant_inactive"));
        if (!source || Object.keys(source).sort().join(",") !== "channel_id,question_message_id,source_revision" || typeof source.channel_id !== "string" || !source.channel_id || typeof source.question_message_id !== "string" || !source.question_message_id || !Number.isInteger(source.source_revision) || source.source_revision < 0) return Promise.reject(new Error("invalid_source_ids"));
        return authorized("/v1/jobs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(source) });
      },
      pending(channelId, cursor) {
        if (options.businessActive && !options.businessActive()) return Promise.reject(new Error("assistant_inactive"));
        if (typeof channelId !== "string" || !channelId || (cursor !== null && typeof cursor !== "string")) return Promise.reject(new Error("invalid_pending_scope"));
        return authorized("/v1/jobs/pending", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ channel_id: channelId, cursor }) });
      },
      libraryTree(channel) { return libraryRequest("tree", { channel_id: channel }); },
      saveLibrarySelection(channel, courses) { return libraryRequest("selection", { channel_id: channel, courses }); },
      nativePdfAttachments(channel, cursor) { return libraryRequest("attachments", { channel_id: channel, cursor }); },
      privateFiles(channel, course) { return libraryRequest("private-files", { channel_id: channel, course_ref: course }); },
      stagePrivatePdf(channel, source, course) { return libraryRequest("pdf", { channel_id: channel, source_message_id: source, course_ref: course }); },
      libraryStatus(channel, job) { return libraryRequest("status", { channel_id: channel, job_id: job }); },
      async refresh() { await exchange(true); },
      async logout() {
        assertActive();
        // Fence in-flight refresh/context before revoking; never resurrect access.
        blocked = true; epoch += 1; access = null; expires = 0;
        const pending = flight;
        if (pending) { try { await pending; } catch (_) {} }
        try {
          await session();
          await request("/auth/logout", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: "{}" });
        } finally { clear(); emit("raven-bridge:signed-out", {}); }
      }
    });
  }
  function createHandoffConsumer(options) {
    let generation = 0, socket = null, connecting = null;
    const inFlight = new Set();
    function current(epoch) { return epoch === generation && options.active(); }
    async function submit(item, channel, epoch) {
      if (!current(epoch)) return;
      const key = JSON.stringify([epoch, channel, item.question_message_id, item.source_revision]);
      if (inFlight.has(key)) return;
      inFlight.add(key);
      try {
        const accepted = await options.adapter.submit({ channel_id: channel, question_message_id: item.question_message_id, source_revision: item.source_revision });
        if (current(epoch)) options.emit("raven-bridge:job-accepted", { job_id: accepted.job_id, question_message_id: item.question_message_id });
      } finally { inFlight.delete(key); }
    }
    async function recover(context, epoch) {
      // Explicit finite work; no background polling outside native events.
      let remaining = 256;
      for (const channel of context.thread_channels) {
        let cursor = null;
        do {
          if (!current(epoch)) return;
          const page = await options.adapter.pending(channel, cursor);
          if (!current(epoch)) return;
          if (!page || !Array.isArray(page.items) || page.items.length > 32 || (page.next_cursor !== null && (page.items.length !== 32 || typeof page.next_cursor !== "string" || !page.next_cursor || page.next_cursor === cursor))) throw new Error("invalid_pending_page");
          for (const item of page.items) {
            if (remaining-- <= 0) throw new Error("pending_recovery_bound");
            await submit(item, channel, epoch);
            if (!current(epoch)) return;
          }
          cursor = page.next_cursor;
        } while (cursor !== null);
      }
    }
    async function event(item, epoch) {
      if (!current(epoch) || !item || Object.keys(item).sort().join(",") !== "channel_id,question_message_id,source_revision") return;
      // Event metadata is a hint, never authority. Native context and submit
      // independently recheck owner/channel/source/revision before persistence.
      const context = await options.adapter.context();
      if (!current(epoch) || !context.thread_channels.includes(item.channel_id)) return;
      await submit(item, item.channel_id, epoch);
    }
    return Object.freeze({
      async activate(context) {
        const epoch = generation;
        if (!current(epoch)) return;
        if (!socket && !connecting) {
          const connection = options.connectSocket();
          connecting = connection;
          try {
            const candidate = await connection;
            if (!current(epoch)) { candidate.disconnect(); return; }
            socket = candidate;
            socket.on("raven_assistant_handoff", item => { event(item, epoch).catch(() => { if (current(epoch)) options.emit("raven-bridge:handoff-unavailable", {}); }); });
            socket.on("connect", () => { if (current(epoch)) options.adapter.context().then(fresh => recover(fresh, epoch)).catch(() => { if (current(epoch)) options.emit("raven-bridge:handoff-unavailable", {}); }); });
            socket.connect();
          } finally { if (connecting === connection) connecting = null; }
        }
        await recover(context, epoch);
      },
      deactivate() { generation += 1; inFlight.clear(); connecting = null; if (socket) socket.disconnect(); socket = null; }
    });
  }
  if (typeof module !== "undefined" && module.exports) module.exports = { createBrowserAdapter, createRouteScope, createHandoffConsumer };
  if (root && root.document) {
    const script = root.document.currentScript;
    if (!script || root.ravenChatBridgeBrowser) return;
    if (!script.dataset.parentChannel) return;
    const route = createRouteScope({ parent: script.dataset.parentChannel, thread: script.dataset.initialThread || null, path: () => root.location.pathname });
    // A server-only return marker prevents a cookie-blocked redirect loop.
    // It contains no credential or destination and is removed before requests.
    let autoAttempted = root.location.hash === "#raven-assistant-auth-return";
    if (autoAttempted && root.history) {
      root.history.replaceState(root.history.state, "", root.location.pathname + (root.location.search || ""));
    }
    let handoff = null, panel = null, panelEpoch = 0;
    async function activatePanel(context) {
      if (script.dataset.browserDispatch !== "true" || !route.active()) return;
      const asset = script.dataset.libraryAsset, stylesheet = script.dataset.libraryStyle;
      if (!/^\/assets\/raven_chat_bridge\/js\/library_panel\.js\?v=[a-f0-9]{64}$/.test(asset || "") || !/^\/assets\/raven_chat_bridge\/js\/library_panel\.css\?v=[a-f0-9]{64}$/.test(stylesheet || "")) return;
      const generation = panelEpoch;
      if (!root.ravenBridgeLibraryPanel) await import(asset);
      if (generation !== panelEpoch || !route.active()) return;
      if (!panel) panel = root.ravenBridgeLibraryPanel.createLibraryPanel({ document: root.document, adapter, active: route.active, channel: context => route.thread() || context.parent_channel, stylesheet });
      await panel.activate(context);
    }
    const adapter = createBrowserAdapter({ prefix: script.dataset.apiPrefix, active: route.credentialsActive, businessActive: route.active, intent: () => route.thread(), acceptContext: route.accept, fetch: root.fetch.bind(root), navigate: path => root.location.assign(path), emit: (name, detail) => {
      root.dispatchEvent(new root.CustomEvent(name, { detail }));
      if (name === "raven-bridge:ready" && handoff) handoff.activate(detail.context).catch(() => root.dispatchEvent(new root.CustomEvent("raven-bridge:handoff-unavailable", { detail: {} })));
      if (name === "raven-bridge:ready") activatePanel(detail.context).catch(() => root.dispatchEvent(new root.CustomEvent("raven-bridge:library-unavailable", { detail: {} })));
      if (name === "raven-bridge:auth-required" && detail.reason === "missing_session" && !autoAttempted && route.active()) {
        autoAttempted = true;
        adapter.start();
      }
      if (name === "raven-bridge:auth-required" || name === "raven-bridge:signed-out") route.forget();
    } });
    Object.defineProperty(root, "ravenChatBridgeBrowser", { value: adapter, configurable: false });
    if (script.dataset.browserDispatch === "true") {
      const socketSite = script.dataset.socketSite;
      const socketAsset = script.dataset.socketAsset;
      if (!/^[a-zA-Z0-9][a-zA-Z0-9.-]{0,253}$/.test(socketSite || "") || !/^\/assets\/raven_chat_bridge\/js\/socket_client\.js\?v=[a-f0-9]{64}$/.test(socketAsset || "")) return;
      handoff = createHandoffConsumer({ adapter, active: route.active,
        emit: (name, detail) => root.dispatchEvent(new root.CustomEvent(name, { detail })),
        connectSocket: async () => {
          // Native Socket.IO protocol, site namespace, and ambient Frappe
          // session authenticate its private user room. Never a bearer token.
          if (!root.ravenChatBridgeSocketIO) await import(socketAsset);
          return root.ravenChatBridgeSocketIO(root.location.origin + "/" + socketSite, {
            withCredentials: true, reconnectionAttempts: 3, autoConnect: false
          });
        }
      });
    }
    let previousPath = null, scheduled = false;
    function activateRoute() {
      scheduled = false;
      const path = root.location.pathname;
      if (path === previousPath) return;
      previousPath = path;
      adapter.deactivate();
      if (handoff) handoff.deactivate();
      panelEpoch += 1;
      if (panel) panel.deactivate();
      const probe = route.beginProbe();
      if (route.active() || probe) adapter.initialize().finally(() => {
        route.endProbe(probe);
        // A navigation during one finite metadata probe is retried for the
        // current path only after that request settles, never in parallel.
        if (root.location.pathname !== path) { previousPath = null; schedule(); }
      });
    }
    function schedule() {
      if (scheduled) return;
      scheduled = true;
      root.requestAnimationFrame(activateRoute);
    }
    root.addEventListener("popstate", schedule);
    root.document.addEventListener("click", schedule, true);
    // Observe structure changes only; never read/collect DOM text or poll a network.
    const observer = new root.MutationObserver(schedule);
    observer.observe(root.document.documentElement, { childList: true, subtree: true });
    activateRoute();
  }
})(typeof window === "undefined" ? null : window);
