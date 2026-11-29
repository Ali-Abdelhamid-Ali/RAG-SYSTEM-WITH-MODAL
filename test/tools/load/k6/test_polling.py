"""Run the actual k6 JavaScript with virtual time and in-process HTTP doubles."""
from pathlib import Path
import json
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]
SUITE = ROOT / 'tools/load/k6'

# k6 sleep advances a virtual clock: every request has a deterministic timestamp.
RUNNER = r'''
const vm=require('vm'),fs=require('fs'),path=require('path');
const input=JSON.parse(fs.readFileSync(0,'utf8')),root=input.root;
let now=0;const requests=[],checks=[],metrics=[],logs=[];
const context=vm.createContext({__ENV:{POLL_TIMEOUT_SECONDS:'6',POLL_INTERVAL_SECONDS:'0.1',...input.env},ArrayBuffer,Uint8Array,
 Date:class extends Date{static now(){return now;}},console:{error:s=>logs.push(JSON.parse(s))},
 open:(p,mode)=>{const b=p==='/bank'?Buffer.from((input.bank||[]).map(JSON.stringify).join('\n')):fs.readFileSync(p.replace('/suite',root));return mode==='b'?Uint8Array.from(b).buffer:b.toString();}});
const envelope=data=>({message:{data,meta:{server_time:'2026-11-29T00:00:00Z'}}});
const turn={request_id:'req',status:'answered',message:'done',citations:[],search_truncated:false,answer:'done'};
let postCount=0,getCount=0;
const rootMessage={name:'q1',owner:'s1@load-test.invalid',message_type:'Text',channel_id:'dm',creation:'2026-11-29 00:00:00'};
const reply=(text,edited=false)=>({name:'bot-1',owner:'assistant@load-test.invalid',channel_id:'dm',creation:'2026-11-29 00:00:01',modified:edited?'2026-11-29 00:00:02':'2026-11-29 00:00:01',linked_message:'q1',content:text,is_edited:edited?1:0,edited});
function httpRequest(method,url,body,options){
 const wire=body instanceof ArrayBuffer?Buffer.from(body).toString():null;
 requests.push({method,url,time:now,body:typeof body==='string'?JSON.parse(body):null,wire,tags:options.tags,timeout:options.timeout});
 let status=200,data={},headers={};
 if(input.mode.startsWith('raven')){
  if(method==='POST'){status=201;data={messages:[rootMessage]};}
  else if(url.includes('/_load/raven/messages/')){data={message:reply(['raven-timeout','raven-notice'].includes(input.mode)?'⏳':'final answer',true)};}
  else{getCount++;data={messages:getCount===1?[]:input.mode==='raven-notice'&&getCount>2?[{...reply('⚠ حاول لاحقًا'),name:'notice-1'}]:[reply(input.mode==='raven-fast'?'final answer':'⏳',input.mode==='raven-fast')],cursor:String(getCount)};}
 }else if(url.endsWith('/ask')){
  postCount++;
  const b=wire?{request_id:/name="request_id"\r\n\r\n([^\r]+)/.exec(wire)[1]}:JSON.parse(body);turn.request_id=b.request_id;
  if(input.mode==='forbidden'){status=403;data=envelope({message:'You are not enrolled in this course.'});}
  else if(input.mode==='backoff-timeout'||postCount<3){status=503;headers={'Retry-After':input.mode==='backoff-timeout'?'100':'2'};data={error:'image_store_unavailable'};}
  else data=envelope(input.mode==='turn-backoff'?{...turn,status:'request_in_progress'}:turn);
 }else if(url.includes('/turns/')){
  getCount++;
  if(getCount===1){status=503;headers={'Retry-After':'0'};data={error:'image_store_unavailable'};}
  else data=envelope(turn);
 }
 return {status,headers,error_code:0,json:()=>data};
}
const stubs={
 'k6':{check:(v,c)=>{for(const [name,fn] of Object.entries(c))checks.push({name,ok:!!fn(v)});return true;},sleep:s=>{if(s<=0)throw Error('invalid sleep');now+=s*1000;}},
 'k6/data':{SharedArray:class{constructor(_,f){return f();}}},
 'k6/execution':{default:{scenario:{name:'contract-all',iterationInTest:0},instance:{currentTestRunDuration:0}}},
 'k6/http':{default:{request:httpRequest,expectedStatuses:(...v)=>v,file:()=>null}},
 'k6/metrics':Object.fromEntries(['Counter','Trend','Rate'].map(type=>[type,class{constructor(name){this.name=name;}add(value,tags){metrics.push({name:this.name,value,tags});}}])),
 'k6/encoding':{default:{}},
 [root+'/lib/auth.js']:{actor:()=>({student:'1',owner:'s1@load-test.invalid'})},
};
(async()=>{
 const cache=new Map();
 async function load(id){
  if(cache.has(id))return cache.get(id);
  let m;if(stubs[id]){const exports=stubs[id];m=new vm.SyntheticModule(Object.keys(exports),function(){for(const [k,v] of Object.entries(exports))this.setExport(k,v);},{context,identifier:id});}
  else m=new vm.SourceTextModule(fs.readFileSync(id,'utf8'),{context,identifier:id});
  cache.set(id,m);return m;
 }
 const target=await load(root+'/lib/journeys/'+(input.mode.startsWith('raven')?'raven':'mobile')+'.js');
 await target.link((id,parent)=>load(id.startsWith('.')?path.resolve(path.dirname(parent.identifier),id):id));await target.evaluate();
 if(input.mode.startsWith('raven'))target.namespace.sendAndWait('lt-1');
 else target.namespace.ask('lt-1',input.extra||{},input.images||0,input.journey||null);
 process.stdout.write(JSON.stringify({requests,checks,metrics,logs,now}));
})().catch(e=>{console.error(e);process.exitCode=1});
'''


def run_journey(mode, env=None, **options):
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    result = subprocess.run(['node','--experimental-vm-modules','-e',RUNNER],input=json.dumps({'root':str(SUITE),'mode':mode,'env':env or {},**options}),text=True,capture_output=True,timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def values(result, metric):
    return [point['value'] for point in result['metrics'] if point['name'] == metric]


def test_actual_raven_journey_pins_placeholder_then_reads_its_edit():
    result = run_journey('raven-edit')
    assert any('/_load/raven/messages/bot-1' in r['url'] for r in result['requests'])
    assert values(result,'questions_completed') == [1]
    assert values(result,'journey_timeouts') == []
    assert all(c['ok'] for c in result['checks'])
    gets = [r['time'] for r in result['requests'] if r['method']=='GET']
    assert all(b-a >= 1000 for a,b in zip(gets,gets[1:]))


def test_actual_raven_journey_accepts_an_edit_before_first_poll_and_times_out():
    fast = run_journey('raven-fast')
    assert values(fast,'questions_completed') == [1]
    assert all(c['ok'] for c in fast['checks'])
    blocked = run_journey('raven-timeout')
    assert values(blocked,'journey_timeouts') == [1]
    assert not values(blocked,'questions_completed')
    assert len(blocked['requests']) <= 7 and blocked['now'] <= 6000
    assert all(float(r['timeout'].removesuffix('ms')) <= 6000-r['time'] for r in blocked['requests'])


def test_mobile_backoff_reuses_id_and_course_until_success():
    result = run_journey('backoff',{'COURSE_REF':'lms:course:registered'})
    posts = [r for r in result['requests'] if r['method']=='POST']
    assert len(posts) == 3
    assert len({r['body']['request_id'] for r in posts}) == 1
    assert {r['body']['course'] for r in posts} == {'registered'}
    assert [r['time'] for r in posts] == [0,2000,4000]
    assert values(result,'protection_responses') == [1,1]
    assert not any(values(result,'load_server_errors'))
    assert values(result,'questions_completed') == [1]
    assert all(c['ok'] for c in result['checks'])


def test_mobile_turn_backoff_stays_on_get_and_never_exceeds_poll_budget():
    result = run_journey('turn-backoff',{'POLL_TIMEOUT_SECONDS':'12'})
    gets = [r for r in result['requests'] if r['method']=='GET']
    assert len(gets) == 2
    assert gets[1]['time']-gets[0]['time'] >= 1000
    assert values(result,'questions_completed') == [1]
    assert all(c['ok'] for c in result['checks'])


def test_retry_after_beyond_deadline_is_a_single_timeout_not_a_failed_parse():
    result = run_journey('backoff-timeout')
    assert len(result['requests']) == 1
    assert values(result,'journey_timeouts') == [1]
    assert not any(c['name']=='turn: schema' for c in result['checks'])


def test_unplanned_not_enrolled_remains_a_failure_and_names_the_journey():
    result = run_journey('forbidden')
    assert values(result,'questions_completed') == []
    assert any(not c['ok'] for c in result['checks'])
    assert result['logs'] == [{'event':'load_refusal','journey':'mobile_course','endpoint':'/v1/assistant/ask','reason':'not_enrolled'}]
    assert result['requests'][0]['tags']['journey'] == 'mobile_course'


def test_image_503_backoff_preserves_request_id_images_and_enrolled_course():
    result = run_journey('backoff',{'COURSE':'registered'},images=4,journey='mobile_images')
    posts = [r for r in result['requests'] if r['method']=='POST']
    import re
    ids = [re.search(r'name="request_id"\r\n\r\n([^\r]+)',r['wire']).group(1) for r in posts]
    assert len(posts) == 3 and len(set(ids)) == 1
    assert all(r['wire'].count('name="image"') == 4 for r in posts)
    assert all('name="course"\r\n\r\nregistered' in r['wire'] for r in posts)
    assert all(r['tags']['journey']=='mobile_images' for r in posts)
    assert values(result,'questions_completed') == [1]
    assert all(c['ok'] for c in result['checks'])


def test_raven_separate_terminal_notice_stops_polling_after_pinning():
    result = run_journey('raven-notice')
    assert values(result,'journey_timeouts') == []
    assert values(result,'questions_completed') == [1]
    assert any(m['tags']['reason']=='raven_notice' for m in result['metrics'] if m['name']=='protection_responses')
    assert all(c['ok'] for c in result['checks'])


def test_mismatched_course_and_course_ref_fail_before_any_request():
    with pytest.raises(AssertionError,match='COURSE and COURSE_REF'):
        run_journey('backoff',{'COURSE':'other','COURSE_REF':'lms:course:registered'})


def test_bank_mobile_uses_course_and_lesson():
    bank = [{'text': 'A', 'course': 'microbiology', 'lesson': 'lesson-1'},
            {'text': 'B', 'course': 'geometrical-optics'}]
    result = run_journey('backoff', {'QUESTIONS_FILE': '/bank', 'QUESTIONS_OFFSET_RAVEN': '1'}, bank=bank)
    body = next(row['body'] for row in result['requests'] if row['url'].endswith('/ask'))
    assert (body['question'], body['course'], body['material'], body['lessons']) == (
        'A', 'microbiology', 'selection', ['lesson-1'])


def test_bank_mobile_falls_back_to_course():
    bank = [{'text': 'A', 'course': 'microbiology'}, {'text': 'B', 'course': 'geometrical-optics'}]
    result = run_journey('backoff', {'QUESTIONS_FILE': '/bank', 'QUESTIONS_OFFSET_RAVEN': '1'}, bank=bank)
    body = next(row['body'] for row in result['requests'] if row['url'].endswith('/ask'))
    assert (body['question'], body['course'], body['material']) == ('A', 'microbiology', 'course')
    assert 'lessons' not in body
