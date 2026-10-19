"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8");

function browser({token = "SYNTHETIC-CSRF", path = "/raven", ok = true, personal = false} = {}) {
  const calls = [], windows = {}, handlers = {};
  let observers = 0;
  class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.handlers = {}; this.attrs = {}; this.dataset = {}; this.style = {}; this.textContent = ""; this._value = ""; }
    append(...nodes) { this.children.push(...nodes); }
    setAttribute(k, v) { this.attrs[k] = v; }
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); }
    get options() { return this.children.filter(x => x.tag === "option"); }
    get value() { return this._value || this.options[0]?.value || ""; }
    set value(v) { this._value = v; }
    matches(tag) { return this.tag === tag; }
    closest(tag) { return this.matches(tag) ? this : null; }
    querySelectorAll(selector) {
      const result = [];
      for (const child of this.children) {
        if (selector === "p" && child.tag === "p") result.push(child);
        if (selector === 'dialog[data-assistant-viewer="true"]' && child.tag === "dialog" && child.dataset.assistantViewer === "true") result.push(child);
        result.push(...child.querySelectorAll(selector));
      }
      return result;
    }
    showModal() { this.open = true; }
    close() { this.open = false; for (const fn of this.handlers.close || []) fn(); }
    remove() { this.removed = true; }
    set innerHTML(_) { throw new Error("unsafe rendering"); }
  }
  const document = {readyState: "complete", body: new Element("body"), createElement: tag => new Element(tag),
    addEventListener: (k, fn) => (handlers[k] ||= []).push(fn),
    querySelectorAll: sel => document.body.querySelectorAll(sel)};
  const window = {crypto: {randomUUID: () => "ec94dc8b-02a3-48b1-a844-753b6484c660"}, csrf_token: token, location: {pathname: path, assign(value) { this.assigned = value; }},
    addEventListener: (k, fn) => (windows[k] ||= []).push(fn),
    async fetch(url, options) {
      calls.push({url, options});
      let message = {};
      if (url.endsWith("open_assistant")) message = {parent_channel_id: "own-dm", raven_path: "/raven/dm-channel/own-dm"};
      if (personal && url.endsWith("open_assistant")) message = {personal: true, owner: {assistant_id: "ec94dc8b-02a3-48b1-a844-753b6484c660"}, display_name: "Student Assistant", raven_path: "/raven/dm-channel/own-dm"};
      if (url.endsWith("list_conversations")) message = {items: [], next_cursor: null};
      if (url.endsWith("new_conversation")) message = {conversation: {channel_id: "7be6cdd8-62fb-4841-9001-b6856919997b"}, raven_path: "/raven/dm-channel/own-dm/thread/7be6cdd8-62fb-4841-9001-b6856919997b"};
      if (url.endsWith("library_tree")) message = {courses: [{course_id: "C"}]};
      if (url.endsWith("view_answer")) message = {answer: "<img src=x onerror=bad>"};
      return {ok, async json() { return {message}; }};
    }};
  const context = vm.createContext({window, document, MutationObserver: class { constructor() { observers++; } observe() {} }});
  const run = () => vm.runInContext(source, context);
  return {run, document, window, calls, handlers, windows, Element, observerCount: () => observers};
}

(async () => {
  const b = browser();
  b.run(); b.run();
  assert.equal(b.document.body.children.filter(x => x.tag === "button").length, 1);
  assert.equal(b.observerCount(), 1);
  assert.equal(b.handlers.click.length, 1);
  assert.equal(b.windows.pagehide.length, 1);
  // No global frappe.call/session/boot exists in this native SPA fixture.
  await b.document.body.children.find(x => x.tag === "button").handlers.click[0]();
  assert.equal(b.calls.length, 2);
  for (const call of b.calls) {
    assert.equal(call.options.method, "POST");
    assert.equal(call.options.credentials, "same-origin");
    assert.equal(call.options.mode, "same-origin");
    assert.equal(call.options.redirect, "error");
    assert.equal(call.options.headers["X-Frappe-CSRF-Token"], "SYNTHETIC-CSRF");
    assert.equal(call.options.headers.Authorization, undefined);
    assert.ok(call.url.startsWith("/api/method/raven_chat_bridge."));
    assert.equal(JSON.parse(call.options.body).owner, undefined);
  }
  const selection = b.document.body.children.find(x => x.tag === "dialog");
  await selection.children.find(x => x.tag === "button" && x.textContent === "Open assistant").handlers.click[0]();
  assert.equal(b.window.location.assigned, "/raven/dm-channel/own-dm");
  assert.deepEqual(JSON.parse(b.calls[2].options.body), {channel_id: "own-dm", course_id: "C"});
  const card = new b.Element("p");
  card.textContent = JSON.stringify({type: "assistant_answer_reference", status: "ready",
    answer_id: "123e4567-e89b-42d3-a456-426614174000", job_id: "123e4567-e89b-42d3-a456-426614174001"});
  b.document.body.append(card);
  await b.handlers.click[0]({target: card, type: "click", preventDefault() {}});
  const viewer = b.document.body.children.find(x => x.dataset.assistantViewer === "true");
  assert.equal(viewer.children[0].textContent, "<img src=x onerror=bad>");
  b.windows.pagehide[0]();
  assert.equal(viewer.children[0].textContent, "");
  for (const token of ["", "bad\nvalue"]) {
    const missing = browser({token}); missing.run();
    await missing.document.body.children.find(x => x.tag === "button").handlers.click[0]();
    assert.equal(missing.calls.length, 0);
  }
  const error = browser({ok: false}); error.run();
  await error.document.body.children.find(x => x.tag === "button").handlers.click[0]();
  assert.equal(error.document.body.children.find(x => x.tag === "output").textContent, "Assistant unavailable.");
  const personal = browser({personal: true}); personal.run();
  await personal.document.body.children.find(x => x.tag === "button").handlers.click[0]();
  const panel = personal.document.body.children.find(x => x.tag === "dialog");
  assert.equal(panel.children[0].textContent, "Student Assistant");
  await panel.children.find(x => x.tag === "button" && x.textContent === "محادثة جديدة").handlers.click[0]();
  assert.ok(personal.calls.some(x => x.url.endsWith("new_conversation")));
  const row = panel.children.find(x => x.tag === "section").children[0];
  await row.children.find(x => x.textContent === "فتح المحادثة").handlers.click[0]();
  assert.ok(personal.window.location.assigned.includes("/thread/"));
  for (const call of personal.calls) {
    assert.equal(call.options.mode, "same-origin"); assert.equal(call.options.redirect, "error");
    assert.equal(call.options.headers.Authorization, undefined);
    assert.equal(JSON.parse(call.options.body).owner, undefined);
  }
  const other = browser({path: "/app"}); other.run(); assert.equal(other.document.body.children.length, 0);
  console.log("A0 UI portable fixture passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
