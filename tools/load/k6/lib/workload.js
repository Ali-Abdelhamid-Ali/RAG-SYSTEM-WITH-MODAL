import { check, sleep } from 'k6';
import exec from 'k6/execution';
import { Trend, Rate } from 'k6/metrics';
import { token } from './auth.js';
import { client } from './client.js';
import { envelope, turnSchema } from './checks.js';
import { uuid, question } from './data.js';
const answerTime = new Trend('ask_to_answer_ms', true);
const answered = new Rate('ask_answered');
export function askFlow() {
  const t=token(), id=uuid(), start=Date.now();
  let r=client.ask(t,{request_id:id, question:question(exec.scenario.iterationInTest), material:'none'});
  let d=envelope(r,'ask');
  check(d, {'ask: turn schema': x => turnSchema(x,id)});
  const deadline=start + Number(__ENV.POLL_TIMEOUT_SECONDS || 60)*1000;
  while (d && d.status === 'request_in_progress' && Date.now() < deadline) {
    const raw = r.headers['Retry-After'];
    let wait = Number(raw);
    if (!Number.isFinite(wait) || wait < 0 || raw === undefined) { const date=Date.parse(raw); wait=Number.isFinite(date) ? Math.max(0,(date-Date.now())/1000) : 1; }
    if (Date.now() + wait*1000 >= deadline) break;
    sleep(wait); r=client.turn(t,id); d=envelope(r,'turn');
    check(d, {'turn: schema': x => turnSchema(x,id)});
  }
  const ok=!!d && d.status === 'answered';
  answered.add(ok); if (ok) answerTime.add(Date.now()-start);
  check(d, {'ask: answered': () => ok});
  return {t,id,d};
}
export const thresholds = {'http_req_failed':['rate<0.001'], 'ask_to_answer_ms':['p(95)<=10000'], 'ask_answered':['rate>0.99'], 'checks':['rate>0.99'], 'dropped_iterations':['count==0']};
export function summary(data) {
  const json=JSON.stringify(data,null,2); const safe=json.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  return {'summary.json':json, 'summary.html':`<!doctype html><html><head><meta charset="utf-8"><title>k6 summary</title></head><body><h1>k6 summary</h1><pre>${safe}</pre></body></html>`};
}
