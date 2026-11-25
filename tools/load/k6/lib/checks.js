import { check } from 'k6';
const statuses = ['answered','answer_partial','no_sources','search_incomplete','no_answer','provider_unavailable','provider_invalid','privacy_blocked','invalid_request','request_in_progress','retention_unconfigured'];
export function data(r) { try { return r.json().message.data; } catch (_) { return null; } }
export function envelope(r, label, expected=200) {
  let body; try { body=r.json(); } catch (_) { body=null; }
  check(r, {[`${label}: HTTP ${expected}`]: x => x.status === expected, [`${label}: envelope`]: () => !!(body && body.message && body.message.data && body.message.meta && typeof body.message.meta.server_time === 'string')});
  return body && body.message && body.message.data;
}
export function turnSchema(d, id) { return !!d && statuses.includes(d.status) && d.request_id === id && typeof d.message === 'string' && Array.isArray(d.citations) && typeof d.search_truncated === 'boolean' && (d.answer === null || typeof d.answer === 'string'); }
