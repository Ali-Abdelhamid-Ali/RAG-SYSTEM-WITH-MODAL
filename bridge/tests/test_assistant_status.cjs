'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.style = {}; this.handlers = {}; this.attributes = {}; this.value = ''; this.parentNode = null; }
  get textContent() { return this.value + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.value = value; this.children = []; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(key, fn) { (this.handlers[key] ||= []).push(fn); }
  append(...elements) { for (const element of elements) { element.parentNode = this; this.children.push(element); } }
  remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(child => child !== this); }
  matches(selector) { return selector === this.tagName || (selector.startsWith('dialog[') && this.tagName === 'dialog' && this.dataset.assistantViewer === 'true'); }
  querySelectorAll(selector) { return this.children.flatMap(child => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]); }
  closest(selector) { return this.matches(selector) ? this : this.parentNode?.closest(selector); }
  showModal() { this.shown = true; }
  close() { for (const fn of this.handlers.close || []) fn(); }
}
const flush = async () => { await new Promise(resolve => setImmediate(resolve)); };
(async () => {
  const body = new Element('body'), docHandlers = {}, windowHandlers = {}, sockets = {}, calls = [];
  let observer, pendingView = null;
  const job = '00000000-0000-4000-8000-000000000001', answer = '00000000-0000-4000-8000-000000000002';
  const event = {job_id: job, channel_id: 'dm-a', source_id: 'question-a', source_revision: 1, sequence: 1,
    card_id: 'a'.repeat(64), answer_id: null, answer_mode: 'grounded', status: 'received'};
  let snapshot = [{...event}];
  const card = new Element('p'); card.textContent = JSON.stringify({type: 'assistant_question_reference', ...event}); body.append(card);
  const document = {body, readyState: 'complete', createElement: tag => new Element(tag),
    querySelectorAll: selector => body.querySelectorAll(selector), addEventListener: (key, fn) => { docHandlers[key] = fn; }};
  const frappe = {session: {user: 'owner-a'}, realtime: {on: (key, fn) => { sockets[key] = fn; }}, call: async (input) => {
    calls.push(input);
    if (input.method.endsWith('library_tree')) {
      if (input.args.channel_id !== 'dm-a') throw Error('Not assistant channel');
      return {message: {channel_id: 'dm-a', courses: [], display_label: 'مساعد الطالب', statuses: snapshot}};
    }
    if (input.method.endsWith('view_answer')) {
      if (pendingView) return new Promise(resolve => { pendingView.resolve = resolve; });
      return {message: {answer: '<script>TEST private answer</script>', answer_mode: 'general', warning: 'إجابة عامة غير مستندة إلى مواد الجامعة'}};
    }
    throw Error(input.method);
  }};
  const window = {frappe, location: {pathname: '/raven/dm-channel/dm-a'}, addEventListener: (key, fn) => { windowHandlers[key] = fn; }};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../raven_chat_bridge/public/js/assistant.js'), 'utf8'), {
    window, document, frappe, MutationObserver: class { constructor(fn) { observer = fn; } observe() {} },
  });
  await flush();
  const label = body.children.find(child => child.dataset.assistantLabel);
  assert.equal(label.textContent, 'مساعد الطالب');
  assert.equal(card.textContent, 'تم استلام السؤال');
  sockets.assistant_status({...event, sequence: 2, status: 'searching'});
  assert.equal(card.textContent, 'جارٍ البحث في المصادر');
  sockets.assistant_status({...event, sequence: 3, status: 'generating'});
  assert.equal(card.textContent, 'جارٍ التوليد');
  for (const bad of [{...event, sequence: 2, status: 'searching'}, {...event, channel_id: 'dm-b', sequence: 99},
    {...event, source_revision: 0, sequence: 99}, {...event, source_revision: 1, sequence: 99, answer: 'forbidden'},
    {...event, sequence: 4, status: 'searching'}]) sockets.assistant_status(bad);
  assert.equal(card.textContent, 'جارٍ التوليد');
  snapshot = [{...event, sequence: 4, status: 'deferred'}];
  sockets.connect(); await flush();
  assert.equal(card.textContent, 'المساعد غير متاح مؤقتًا');
  const ready = {...event, sequence: 5, status: 'ready', answer_id: answer, answer_mode: 'general'};
  sockets.assistant_status(ready);
  assert.ok(card.textContent.includes('إجابة عامة غير مستندة إلى مواد الجامعة'));
  await docHandlers.click({type: 'click', target: card, preventDefault() {}});
  const viewer = body.querySelectorAll('dialog[data-assistant-viewer="true"]')[0];
  assert.equal(viewer.children[0].textContent, 'إجابة عامة غير مستندة إلى مواد الجامعة');
  assert.equal(viewer.children[1].textContent, '<script>TEST private answer</script>');
  const output = viewer.children[1];
  window.location.pathname = '/raven/dm-channel/doctor';
  observer([{target: body, addedNodes: []}]); await flush();
  assert.equal(label.textContent, ''); assert.equal(output.textContent, '');
  const before = calls.length;
  sockets.assistant_status({...ready, channel_id: 'doctor', sequence: 99});
  assert.equal(calls.length, before);
  window.location.pathname = '/raven/dm-channel/dm-a'; snapshot = [ready];
  observer([{target: body, addedNodes: []}]); await flush();
  pendingView = {};
  const request = docHandlers.keydown({type: 'keydown', key: 'Enter', target: card, preventDefault() {}});
  await flush();
  frappe.session.user = 'Guest'; observer([{target: body, addedNodes: []}]); await flush();
  pendingView.resolve({message: {answer: 'late private answer'}}); await request;
  assert.equal(body.querySelectorAll('dialog[data-assistant-viewer="true"]').length, 0);
  assert.equal(label.textContent, '');
  frappe.session.user = 'owner-a'; pendingView = null;
  const next = {...event, job_id: '00000000-0000-4000-8000-000000000003', source_revision: 2, sequence: 1,
    card_id: 'b'.repeat(64), status: 'refused'};
  snapshot = [next]; observer([{target: body, addedNodes: []}]); await flush();
  const nextCard = new Element('p'); nextCard.textContent = JSON.stringify({type: 'assistant_question_reference', ...next}); body.append(nextCard);
  observer([{target: body, addedNodes: [nextCard]}]);
  assert.equal(nextCard.textContent, 'تعذّرت الإجابة');
  sockets.assistant_status({...ready, sequence: 999});
  assert.equal(nextCard.textContent, 'تعذّرت الإجابة');
  const legacy = new Element('p'); legacy.textContent = JSON.stringify({type: 'assistant_answer_reference', answer_id: answer, job_id: job, status: 'ready'});
  body.append(legacy); observer([{target: body, addedNodes: [legacy]}]);
  assert.equal(legacy.attributes.role, 'button');
  assert.equal(JSON.stringify(calls).includes('private answer'), false);
  console.log('ASSISTANT_STATUS_BROWSER_PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
