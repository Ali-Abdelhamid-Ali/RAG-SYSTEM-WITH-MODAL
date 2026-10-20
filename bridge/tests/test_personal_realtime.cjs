'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const source = path.resolve(__dirname, '..');
const handlers = require('../raven_chat_bridge/realtime/handlers.js');
async function packet(decision, event='doc_open', args=['Raven Message','M']) {
  const seen = {calls:[], next:[], emits:[]};
  const socket = {user:'owner', data:{}, use(fn){this.middleware=fn;},
    nsp:{to(room){return {emit(...values){seen.emits.push([room,...values]);}};}},
    async frappe_request(url, data, options){seen.calls.push({url,data,options});
      return {ok:true,async text(){return JSON.stringify({message:decision});}};}};
  handlers(socket);
  await socket.middleware([event,...args], error=>seen.next.push(error || null));
  return seen;
}
(async () => {
  const denied=await packet({managed:true,allowed:false});
  assert.equal(denied.next.length,1);assert.equal(denied.next[0].message,'personal_packet_denied');
  const allowed=await packet({managed:true,allowed:true});
  assert.deepEqual(allowed.next,[]); // consumed before native global-room listener
  assert.equal(allowed.calls[0].data.socket_user,'owner');
  assert.equal(allowed.calls[0].url,'/api/method/raven_chat_bridge.personal_realtime.check_packet');
  assert.ok(allowed.calls[0].options.signal);
  const ordinary=await packet({managed:false,allowed:true});assert.deepEqual(ordinary.next,[null]);
  const typing=await packet({managed:true,allowed:true},'raven_channel_typing',['C']);
  assert.deepEqual(typing.emits,[['user:owner','raven_channel_typers',{channel:'C',users:['owner']}]]);
  const malformed=await packet({managed:true,allowed:'yes'});assert.equal(malformed.next[0].message,'personal_packet_denied');
  const unrelated=await packet({},'doc_open',['Course Lesson','L']);assert.deepEqual(unrelated.next,[null]);assert.equal(unrelated.calls.length,0);
  // Use the exact native loader's apps/frappe/realtime -> ../../app/realtime path.
  const temporary=fs.mkdtempSync(path.join(os.tmpdir(),'personal-loader-'));
  try {
    const apps=path.join(temporary,'apps');const app=path.join(apps,'raven_chat_bridge');
    fs.mkdirSync(path.join(apps,'frappe/realtime'),{recursive:true});
    fs.mkdirSync(path.join(app,'realtime'),{recursive:true});
    fs.mkdirSync(path.join(app,'raven_chat_bridge/realtime'),{recursive:true});
    for (const relative of ['realtime/handlers.js','raven_chat_bridge/realtime/handlers.js'])
      fs.copyFileSync(path.join(source,relative),path.join(app,relative));
    const nativePath=path.resolve(apps,'frappe/realtime','../../raven_chat_bridge/realtime/handlers.js');
    assert.equal(typeof require(nativePath),'function');
    assert.equal(fs.readFileSync(path.join(app,'raven_chat_bridge/realtime/handlers.js'),'utf8'),fs.readFileSync(path.join(source,'raven_chat_bridge/realtime/handlers.js'),'utf8'));
  } finally {fs.rmSync(temporary,{recursive:true,force:true});}
  process.stdout.write('personal realtime native loader and packet checks passed\n');
})().catch(()=>{process.stderr.write('personal_realtime_test_failed\n');process.exitCode=1;});
