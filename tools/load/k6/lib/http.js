import http from 'k6/http';
import exec from 'k6/execution';
import {validateOperation} from './schemas/index.js';
import {config} from './config.js';
import {errors,serverErrors,protection,coverage} from './metrics.js';

let activeJourney='api';
export function currentJourney(){return activeJourney;}
export function setJourney(name){const previous=activeJourney;activeJourney=name;return previous;}
export function isBackoff(response){return !!response && response.status===503 && retryAfter(response,-1)>=0;}
function timeout(deadline){
 if(deadline===undefined)return config.timeout;
 const match=/^(\d+)(ms|s|m|h)$/.exec(config.timeout);
 const configured=Number(match[1])*({ms:1,s:1000,m:60000,h:3600000}[match[2]]);
 return Math.max(1,Math.min(configured,deadline-Date.now()))+'ms';
}

export function phase() {
 const name=exec.scenario.name;
 if(name==='recovery')return 'recovery';
 if(name==='spike'){const m=/^(\d+)(ms|s|m|h)$/.exec(config.duration);const duration=Number(m[1])*({ms:0.001,s:1,m:60,h:3600}[m[2]]);const t=exec.instance.currentTestRunDuration/1000;return t<30?'0':t<31?'1':t<31+duration?'2':'3';}
 if(name==='stress'){const m=/^(\d+)(ms|s|m|h)$/.exec(config.duration);const duration=Number(m[1])*({ms:0.001,s:1,m:60,h:3600}[m[2]]);return String(Math.min(2,Math.floor(exec.instance.currentTestRunDuration/1000/duration)));}
 if (['capacity-steps','breakpoint','raven-load'].includes(name)) return String(Math.min(config.steps.length-1, Math.floor(exec.instance.currentTestRunDuration/1000/(config.stepSeconds+1))));
 return '0';
}
export function retryAfter(response, fallback=1) {
 const key=Object.keys(response.headers||{}).find(k=>k.toLowerCase()==='retry-after');
 if(!key)return fallback;
 const raw=response.headers[key], seconds=Number(raw);
 if(String(raw).trim()!=='' && Number.isFinite(seconds)&&seconds>=0)return seconds;
 const date=Date.parse(raw);return Number.isFinite(date)?Math.max(0,(date-Date.now())/1000):fallback;
}
export function classify(r) {
 if (r.status===0)return r.error_code===1050?'timeout':'connection';
 if(r.status===429)return 'rate_limited';
 if(r.status===503){let b;try{b=r.json();}catch(_){b={};}return /queue|capacity/.test(JSON.stringify(b))?'queue_full':'unavailable';}
 if(r.status===401)return 'unauthorized';
 if(r.status===403){let body;try{body=r.json();}catch(_){body={};}return /not.enrolled/i.test(JSON.stringify(body))?'not_enrolled':'forbidden';}
 if([413,417].includes(r.status))return 'validation';
 if(r.status>=500)return 'server';
 if(r.status>=400)return 'client';
 return null;
}
export function request(method,path,body=null,settings={}) {
 const endpoint=settings.endpoint || path.split('?')[0].replace(/[0-9a-f]{8}-[0-9a-f-]{27,}/g,'{id}');
 const tags={endpoint,name:`${method} ${endpoint}`,phase:phase(),journey:settings.journey||activeJourney};
 const expected=settings.expected || [200,201,202,204];
 const response=http.request(method,(settings.base||config.base)+path,body,{headers:settings.headers||{},tags,timeout:timeout(settings.deadline),redirects:0,responseCallback:http.expectedStatuses(...(settings.backoff?[...expected,503]:expected))});
 const backoff=settings.backoff && isBackoff(response);
 if(!backoff && (settings.base||config.base)===config.base)validateOperation(method,path,response);
 coverage.add(1,{endpoint,method});
 const reason=backoff?'backoff':classify(response);
 const unexpected=!backoff && !expected.includes(response.status);
 if(unexpected && reason==='not_enrolled')console.error(JSON.stringify({event:'load_refusal',journey:tags.journey,endpoint,reason}));
 serverErrors.add(unexpected && (response.status>=500 || response.status===0),tags);
 if(reason){(unexpected?errors:protection).add(1,{...tags,reason});}
 return response;
}
export function json(method,path,body,settings={}) {
 return request(method,path,body===null?null:JSON.stringify(body),{...settings,headers:{'Content-Type':'application/json',...(settings.headers||{})}});
}
export function phaseBounds(){
 const name=exec.scenario.name, index=Number(phase());
 const ms=s=>{const m=/^(\d+)(ms|s|m|h)$/.exec(s);return Number(m[1])*({ms:1,s:1000,m:60000,h:3600000}[m[2]]);};
 if(['capacity-steps','breakpoint','raven-load'].includes(name))return [index*(config.stepSeconds+1)*1000,(index+1)*(config.stepSeconds+1)*1000];
 if(name==='stress')return [index*ms(config.duration),(index+1)*ms(config.duration)];
 if(name==='spike'){const d=ms(config.duration);const b=[0,30000,31000,31000+d,61000+d];return [b[index],b[index+1]];}
 if(name==='soak')return [0,ms(config.explicitDuration||'2h')];
 if(['burst','burst-3500'].includes(name))return [0,ms(config.explicitDuration||'1s')];
 if(['smoke','contract','contract-all','protections'].includes(name))return [0,14400000];
 return [0,ms(config.duration)];
}
