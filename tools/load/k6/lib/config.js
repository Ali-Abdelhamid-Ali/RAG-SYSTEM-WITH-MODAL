function number(name, fallback, low, high) {
 const value=Number(__ENV[name] === undefined ? fallback : __ENV[name]);
 if (!Number.isFinite(value) || value<low || value>high) throw new Error(`Invalid ${name}`);
 return value;
}
export function localURL(raw) {
 const value=raw.replace(/\/$/,'');
 const m=/^(https?):\/\/([^/?#]+)(\/[^?#]*)?$/.exec(value);
 if (!m || !/^(?:[a-zA-Z0-9.-]+)(?::[0-9]{1,5})?$/.test(m[2]) || m[2].includes('@') || /[\s\\]/.test(value)) throw new Error('Invalid target URL');
 const host=m[2].split(':')[0];
 if (!['localhost','127.0.0.1','fake-frappe','fake-modal','gateway','api'].includes(host) && __ENV.RAG_K6_ALLOW_REMOTE!=='1') throw new Error('remote URL requires RAG_K6_ALLOW_REMOTE=1');
 return value;
}
function duration(name, fallback) {
 const value=__ENV[name] || fallback;
 if (!/^[1-9]\d*(ms|s|m|h)$/.test(value)) throw new Error(`Invalid ${name}`);
 return value;
}
// COURSE names the LMS document; COURSE_REF names its imported library alias.
const course=__ENV.COURSE || ((__ENV.COURSE_REF||'').startsWith('lms:course:')?__ENV.COURSE_REF.slice('lms:course:'.length):'anatomy');
if(__ENV.COURSE && (__ENV.COURSE_REF||'').startsWith('lms:course:') && __ENV.COURSE_REF!=='lms:course:'+course)throw new Error('COURSE and COURSE_REF name different LMS courses');
export const config={
 base:localURL(__ENV.BASE_URL || 'http://127.0.0.1:18080'),
 raven:localURL(__ENV.FRAPPE_URL || 'http://127.0.0.1:18081'),
 gateway:localURL(__ENV.GATEWAY_URL || 'http://127.0.0.1:28000'),
 course, lesson:__ENV.LESSON || course+'-lesson-1',
 courseRef:__ENV.COURSE_REF || 'lms:course:'+course, chapterRef:__ENV.CHAPTER_REF || 'lms:chapter:'+course+'-chapter-1',
 rate:number('RATE',2,0.01,100000), vus:number('VUS',200,1,100000),
 duration:duration('DURATION','2m'), timeout:duration('HTTP_TIMEOUT','60s'),
 pollSeconds:number('POLL_TIMEOUT_SECONDS',480,1,600), pollInterval:Math.max(1,number('POLL_INTERVAL_SECONDS',1,0.05,30)),
 latency:__ENV.FAKE_LATENCY || 'zero',
 tokensFile:__ENV.TOKENS_FILE||'/tokens', keysFile:__ENV.SERVICE_KEYS_FILE||null,
 mix:__ENV.MIX||'{"mobile_course":40,"mobile_selection":15,"mobile_none":5,"raven_question":25,"mobile_browse":10,"mobile_followup":5}',
 explicitDuration:__ENV.DURATION||null, explicitRate:__ENV.RATE===undefined?null:Number(__ENV.RATE), explicitVus:__ENV.VUS===undefined?null:Number(__ENV.VUS),
 chatModel:__ENV.CHAT_MODEL||'medmo-8b-fp8',embeddingModel:__ENV.EMBEDDING_MODEL||'bge-m3-hybrid-v1',rerankModel:__ENV.RERANK_MODEL||'bge-reranker-v2-m3',
 chat:{chat:__ENV.CHAT_ID,owner:__ENV.CHAT_OWNER,channel:__ENV.CHAT_CHANNEL,message:__ENV.CHAT_MESSAGE_ID,sourceMessage:__ENV.CHAT_SOURCE_MESSAGE_ID},
 foreignFile:__ENV.OTHER_STUDENT_FILE_ID||'00000000-0000-4000-8000-000000000001',
 protectionQueueFull:__ENV.PROTECTION_QUEUE_FULL==='1',protectionBodyBytes:number('PROTECTION_MAX_BODY_BYTES',65536,1024,1048576),authFailureAttempts:number('AUTH_FAILURE_ATTEMPTS',30,1,10000),
 steps:(__ENV.CAPACITY_RATES || '2,4,8,16,24,32,48,64').split(',').map(v=>{const n=Number(v);if(!Number.isFinite(n)||n<=0)throw new Error('Invalid CAPACITY_RATES');return n;}),
 stepSeconds:number('STEP_SECONDS',180,1,3600),
};
if (!['zero','prod','modelled'].includes(config.latency)) throw new Error('Invalid FAKE_LATENCY');

if(!Number.isInteger(config.vus)||!Number.isInteger(config.rate)||config.steps.some(n=>!Number.isInteger(n)))throw new Error('Rates and VUS must be integers');

if(!Number.isInteger(config.authFailureAttempts)||!Number.isInteger(config.protectionBodyBytes))throw new Error('Protection budgets must be integers');
