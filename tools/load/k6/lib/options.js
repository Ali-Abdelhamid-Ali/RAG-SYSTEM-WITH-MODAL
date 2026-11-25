import { thresholds } from './workload.js';
const rate=Number(__ENV.RATE || 1), duration=__ENV.DURATION || '2m';
const vus=Number(__ENV.VUS || Math.max(50,rate*65));
const arrival=(r,d)=>({executor:'constant-arrival-rate',rate:r,timeUnit:'1s',duration:d,preAllocatedVUs:vus,maxVUs:vus,gracefulStop:'65s'});
export function options(kind) {
 let s;
 if(kind==='smoke' || kind==='contract') s={executor:'shared-iterations',vus:1,iterations:1,maxDuration:'2m'};
 if(kind==='load') s={executor:'ramping-arrival-rate',startRate:rate,timeUnit:'1s',preAllocatedVUs:vus,maxVUs:vus,stages:[{target:rate,duration}],gracefulStop:'65s'};
 if(kind==='stress') s={executor:'ramping-arrival-rate',startRate:rate,timeUnit:'1s',preAllocatedVUs:vus,maxVUs:vus,stages:[{target:rate*2,duration},{target:rate*4,duration}],gracefulStop:'65s'};
 if(kind==='spike') s={executor:'ramping-arrival-rate',startRate:rate,timeUnit:'1s',preAllocatedVUs:vus,maxVUs:vus,stages:[{target:rate,duration:'30s'},{target:rate*10,duration:'1s'},{target:rate*10,duration},{target:rate,duration:'30s'}],gracefulStop:'65s'};
 if(kind==='soak') s=arrival(rate,__ENV.DURATION || '1h');
 if(kind==='burst') { s=arrival(Number(__ENV.RATE || 3500),__ENV.DURATION || '1s'); s.preAllocatedVUs=Number(__ENV.VUS || 3500); s.maxVUs=s.preAllocatedVUs; }
 if (!s) throw new Error('Unknown scenario');
 return {scenarios:{[kind]:s},thresholds};
}
