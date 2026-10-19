/* Full auth-only handoff. No transcript, GPU, localStorage or native signing capability. */
(function (root) {
  'use strict';
  const base = '/assistant-api/v2/auth/';
  const domains = Object.freeze({ start: 'browser.auth-start-receipt', exchange: 'browser.token-receipt', refresh: 'browser.token-receipt', logout: 'browser.logout-receipt' });
  let access = null, csrf = null, family = null, rotation = null, pending = false, accessExpiry = 0, familyDeadline = 0;
  const fail = () => { throw new Error('Full authentication unavailable'); };
  const forget = () => { access = null; csrf = null; family = null; rotation = null; accessExpiry = 0; familyDeadline = 0; };
  const bytes = value => new TextEncoder().encode(value);
  const hex = value => Array.from(new Uint8Array(value), b => b.toString(16).padStart(2, '0')).join('');
  const b64 = value => root.btoa(String.fromCharCode(...new Uint8Array(value))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const random = () => b64(root.crypto.getRandomValues(new Uint8Array(32)));
  const sha = async value => hex(await root.crypto.subtle.digest('SHA-256', bytes(value)));
  const strict = (value, required, optional = []) => {
    if (!value || typeof value !== 'object' || Array.isArray(value) || required.some(k => !(k in value)) || Object.keys(value).some(k => !required.includes(k) && !optional.includes(k))) fail();
    return value;
  };
  async function fetchBounded(path, options) {
    const controller = new root.AbortController();
    let reader = null, timer;
    const cancel = () => {
      controller.abort();
      if (reader) Promise.resolve(reader.cancel()).catch(() => {});
    };
    const timeout = new Promise((_, reject) => {
      timer = root.setTimeout(() => { cancel(); reject(new Error('Full authentication unavailable')); }, 10000);
    });
    async function read() {
      const response = await root.fetch(path, { ...options, signal: controller.signal });
      if (controller.signal.aborted) fail();
      if (!(response.headers.get('content-type') || '').startsWith('application/json') || !response.body || typeof response.body.getReader !== 'function') fail();
      reader = response.body.getReader();
      const chunks = []; let size = 0;
      for (;;) {
        const item = await reader.read();
        if (controller.signal.aborted) fail();
        if (item.done) break;
        if (!(item.value instanceof Uint8Array) || item.value.byteLength === 0 || item.value.byteLength > 16384 - size) fail();
        size += item.value.byteLength;
        chunks.push(item.value);
      }
      const data = new Uint8Array(size); let offset = 0;
      for (const chunk of chunks) { data.set(chunk, offset); offset += chunk.byteLength; }
      return { ok: response.ok, value: JSON.parse(new root.TextDecoder('utf-8', { fatal: true }).decode(data)) };
    }
    try { return await Promise.race([read(), timeout]); }
    catch (_) { cancel(); fail(); }
    finally {
      root.clearTimeout(timer);
      if (reader) { try { reader.releaseLock(); } catch (_) {} }
    }
  }
  async function api(operation, body) {
    if (!(operation in domains)) fail();
    const headers = { 'Content-Type': 'application/json' };
    if (operation === 'refresh' || operation === 'logout') {
      if (!csrf) fail();
      headers['X-Assistant-CSRF'] = csrf;
    }
    const transport = await fetchBounded(base + operation, { method: 'POST', credentials: 'same-origin',
      cache: 'no-store', redirect: 'error', headers, body: JSON.stringify(body) });
    const result = transport.value;
    if (operation === 'refresh' && result.contract === 'assistant-v2.1' && result.profile === 'full-r1' && result.domain === 'browser.refresh-reuse') {
      strict(result, ['contract','profile','domain','family_id','consumed_rotation','revocation_id','family_revoked','rebootstrap_required','preserve_durable_data']);
      if (result.family_id !== family || result.family_revoked !== true || result.rebootstrap_required !== true || result.preserve_durable_data !== true) fail();
      // Fence the native family as well; no restoration if either transport fails.
      await native('logout', { family_id: family });
      fail();
    }
    if (result.contract === 'assistant-v2.1' && result.profile === 'full-r1' && result.domain === 'protocol.refusal') {
      const retry = result.retry;
      const error = new Error('Full authentication unavailable');
      if (result.code === 'unavailable' && result.content_returned === false && retry && retry.mode === 'retry-identical-transport' && retry.automatic_paid_dispatch === false && Number.isSafeInteger(retry.retry_after_ms) && retry.retry_after_ms >= 0 && retry.retry_after_ms <= 5000) error.retryAfter = retry.retry_after_ms;
      throw error;
    }
    if (!transport.ok) fail();
    if (result.contract !== 'assistant-v2.1' || result.profile !== 'full-r1' || result.domain !== domains[operation]) fail();
    return result;
  }
  async function native(operation, body) {
    if (!['bootstrap', 'renew', 'logout'].includes(operation) || !root.frappe || typeof root.frappe.csrf_token !== 'string' || !root.frappe.csrf_token) fail();
    const transport = await fetchBounded('/api/method/raven_chat_bridge.full_browser.' + operation,
      { method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: { 'Content-Type': 'application/json', 'X-Frappe-CSRF-Token': root.frappe.csrf_token }, body: JSON.stringify(body) });
    if (!transport.ok) fail();
    const result = transport.value;
    if (!result || !result.message) fail();
    return result.message;
  }
  function accept(receipt) {
    strict(receipt, ['contract', 'profile', 'domain', 'family_id', 'access_token', 'rotation_revision', 'issued_at_ms', 'access_expires_at_ms', 'family_expires_at_ms', 'access_expires_in_seconds', 'refresh_absolute_lifetime_seconds', 'csrf_token', 'refresh_transport']);
    if (typeof receipt.access_token !== 'string' || !/^[A-Za-z0-9_-]{43,128}$/.test(receipt.access_token) || typeof receipt.csrf_token !== 'string' || !/^[A-Za-z0-9_-]{43,128}$/.test(receipt.csrf_token) || receipt.refresh_transport !== 'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/' || receipt.refresh_absolute_lifetime_seconds !== 900 || !Number.isSafeInteger(receipt.rotation_revision) || receipt.rotation_revision < 1 || receipt.access_expires_in_seconds < 1 || receipt.access_expires_in_seconds > 120) fail();
    if (![receipt.issued_at_ms, receipt.access_expires_at_ms, receipt.family_expires_at_ms].every(Number.isSafeInteger) || receipt.access_expires_at_ms <= Date.now() || receipt.access_expires_at_ms - receipt.issued_at_ms !== receipt.access_expires_in_seconds * 1000 || receipt.access_expires_at_ms > receipt.family_expires_at_ms || receipt.family_expires_at_ms - receipt.issued_at_ms > 900000 || (family === receipt.family_id && familyDeadline && familyDeadline !== receipt.family_expires_at_ms)) fail();
    accessExpiry = receipt.access_expires_at_ms; familyDeadline = receipt.family_expires_at_ms;
    access = receipt.access_token; csrf = receipt.csrf_token; family = receipt.family_id; rotation = receipt.rotation_revision;
  }
  async function handoff(renew) {
    if (pending || (renew && !family)) fail();
    pending = true;
    try {
      const verifier = random(), state = random();
      const challenge = b64(await root.crypto.subtle.digest('SHA-256', bytes(verifier)));
      const start = await api('start', { contract: 'assistant-v2.1', profile: 'full-r1', domain: 'browser.auth-start', pkce_challenge: challenge, pkce_method: 'S256', state_digest: await sha(state) });
      strict(start, ['contract', 'profile', 'domain', 'transaction_id', 'nonce', 'issued_at_ms', 'expires_at_ms', 'transaction_transport']);
      if (start.transaction_transport !== 'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/') fail();
      const args = { transaction_id: start.transaction_id, pkce_challenge: challenge, state_digest: await sha(state), nonce_digest: await sha(start.nonce) };
      if (renew) args.family_id = family;
      const authority = strict(await native(renew ? 'renew' : 'bootstrap', args), ['transaction_id', 'family_id', 'code', 'issued_at_ms', 'expires_at_ms']);
      if (authority.transaction_id !== start.transaction_id || (renew && authority.family_id !== family)) fail();
      const exchange = { contract: 'assistant-v2.1', profile: 'full-r1', domain: 'browser.auth-exchange', transaction_id: start.transaction_id, code: authority.code, verifier, state };
      const body = renew ? { contract: 'assistant-v2.1', profile: 'full-r1', domain: 'browser.refresh', family_id: family, rotation_revision: rotation, request_id: root.crypto.randomUUID(), exchange, refresh_transport: 'HttpOnly-cookie-not-JSON' } : exchange;
      let receipt;
      for (let attempt = 0; attempt < 3; attempt++) {
        try { receipt = await api(renew ? 'refresh' : 'exchange', body); break; }
        catch (error) {
          if (attempt === 2 || !Number.isSafeInteger(error.retryAfter) || Date.now() + error.retryAfter >= authority.expires_at_ms) throw error;
          await new Promise(resolve => root.setTimeout(resolve, error.retryAfter));
        }
      }
      if (receipt.family_id !== authority.family_id) fail();
      accept(receipt);
      return status();
    } catch (_) { forget(); fail(); } finally { pending = false; }
  }
  async function logout() {
    if (pending || !family) fail();
    pending = true;
    const boundFamily = family;
    try {
      // Native fence and local API fence are both attempted; neither failure restores tokens.
      const nativeResult = await Promise.allSettled([native('logout', { family_id: boundFamily }), api('logout', { contract: 'assistant-v2.1', profile: 'full-r1', domain: 'browser.logout', family_id: boundFamily, request_id: root.crypto.randomUUID(), csrf_transport: 'family-bound-header' })]);
      if (nativeResult.some(r => r.status !== 'fulfilled')) fail();
      return { authenticated: false };
    } finally { forget(); pending = false; }
  }
  function status() {
    if (familyDeadline && Date.now() >= familyDeadline) forget();
    return Object.freeze({ authenticated: access !== null && Date.now() < accessExpiry, family_id: family, rotation_revision: rotation });
  }
  root.AssistantFullAuth = Object.freeze({ login: () => handoff(false), refresh: () => handoff(true), logout, status });
  root.addEventListener('pagehide', forget);
})(window);
