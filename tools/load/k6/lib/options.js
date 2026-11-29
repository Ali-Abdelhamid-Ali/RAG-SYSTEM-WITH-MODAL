import {config} from './config.js';
import {thresholds} from './thresholds.js';
export function options(kind){
 const base={timeUnit:'1s',preAllocatedVUs:config.vus,maxVUs:config.vus,gracefulStop:'500s'};
 const constant=(rate,duration)=>({...base,executor:'constant-arrival-rate',rate,duration});
 const steps=config.steps.flatMap(target=>[{target,duration:'1s'},{target,duration:config.stepSeconds+'s'}]);
 let s;
 if(['smoke','contract','contract-all','protections'].includes(kind))s={executor:'shared-iterations',vus:1,iterations:1,maxDuration:kind==='smoke'?'10m':'4h'};
 else if(['capacity-steps','breakpoint','raven-load'].includes(kind))s={...base,executor:'ramping-arrival-rate',startRate:config.steps[0],stages:steps};
 else if(kind==='stress')s={...base,executor:'ramping-arrival-rate',startRate:config.rate,stages:[{target:config.rate,duration:config.duration},{target:config.rate*2,duration:config.duration},{target:config.rate*4,duration:config.duration}]};
 else if(kind==='spike')s={...base,executor:'ramping-arrival-rate',startRate:config.rate,stages:[{target:config.rate,duration:'30s'},{target:config.rate*10,duration:'1s'},{target:config.rate*10,duration:config.duration},{target:config.rate,duration:'30s'}]};
 else if(['burst','burst-3500'].includes(kind))s={...constant(Number(config.explicitRate||3500),config.explicitDuration||'1s'),preAllocatedVUs:Number(config.explicitVus||3500),maxVUs:Number(config.explicitVus||3500)};
 else if(['load','mixed-channels','ingestion-under-load','cold-start','chaos','recovery','gateway','soak'].includes(kind))s=constant(config.rate,kind==='soak'?(config.explicitDuration||'2h'):config.duration);
 else throw new Error('Unknown scenario');
 const limits=thresholds(kind);
 const phaseNames=kind==='recovery'?['recovery']:Array.from({length:['capacity-steps','breakpoint','raven-load'].includes(kind)?config.steps.length:kind==='stress'?3:kind==='spike'?4:1},(_,i)=>String(i));
 phaseNames.forEach(i=>{limits[`journey_client_ms{phase:${i}}`]=['p(95)<480000'];limits[`questions_offered{phase:${i}}`]=['count>=0'];limits[`questions_completed{phase:${i}}`]=['count>=0'];});
 return {scenarios:{[kind]:s},thresholds:limits,summaryTrendStats:['avg','min','med','max','p(50)','p(95)','p(99)']};
}
