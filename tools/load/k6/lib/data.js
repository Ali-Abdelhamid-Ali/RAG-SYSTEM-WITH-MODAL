import {SharedArray} from 'k6/data';
import exec from 'k6/execution';
const bankFile=__ENV.QUESTIONS_FILE;
const rows=new SharedArray('load questions',()=>{
 if(bankFile){
  const lines=open(bankFile).split(/\r?\n/).filter(line=>line.trim());
  return lines.map((line,i)=>{const row=JSON.parse(line);if(!row.text||!row.course)throw new Error(`Invalid question at line ${i+1}`);return row;});
 }
 const questions=JSON.parse(open('/suite/lib/data/questions.json'));
 return [...questions.ar,...questions.en,...questions.colloquial];
});
const offsets=JSON.parse(__ENV.QUESTIONS_SCENARIO_OFFSETS||'{}');
const ravenOffset=Number(__ENV.QUESTIONS_OFFSET_RAVEN===undefined?Math.floor(rows.length/2):__ENV.QUESTIONS_OFFSET_RAVEN);
if(bankFile && (!Number.isSafeInteger(ravenOffset)||ravenOffset<1))throw new Error('Invalid QUESTIONS_OFFSET_RAVEN');
const sorted=Object.entries(offsets).sort((a,b)=>a[1]-b[1]);
if(sorted.some(([name,n],i)=>!name||!Number.isSafeInteger(n)||n<0||(i>0&&n-sorted[i-1][1]<2*ravenOffset)))throw new Error('Invalid or overlapping QUESTIONS_SCENARIO_OFFSETS');
let iterationKey='',usedChannels={};
export const usesQuestionBank=!!bankFile;
export function bankIndex(scenario,iteration,channel,scenarioNames){
 if(!Number.isSafeInteger(iteration)||iteration<0||!['mobile','raven'].includes(channel))throw new Error('Invalid question index');
 if(scenarioNames.length>1 && scenarioNames.some(name=>!Object.prototype.hasOwnProperty.call(offsets,name)))throw new Error('Set QUESTIONS_SCENARIO_OFFSETS for every scenario');
 const start=offsets[scenario]===undefined?0:offsets[scenario];
 const next=sorted.find(([,n])=>n>start);
 const end=next?next[1]:rows.length;
 const index=start+(channel==='raven'?ravenOffset:0)+iteration;
 const limit=channel==='mobile'?Math.min(start+ravenOffset,end):end;
 if(index>=limit || index>=rows.length)throw new Error(`Question bank exhausted for ${scenario}/${channel} at iteration ${iteration}`);
 return index;
}
export function bankQuestion(channel){
 const scenario=exec.scenario.name,iteration=exec.scenario.iterationInTest;
 const names=Object.keys((exec.test && exec.test.options && exec.test.options.scenarios)||{[scenario]:true});
 const key=`${scenario}:${iteration}`;
 if(iterationKey!==key){iterationKey=key;usedChannels={};}
 if(usedChannels[channel])throw new Error(`More than one ${channel} bank question in the same iteration`);
 usedChannels[channel]=true;
 return rows[bankIndex(scenario,iteration,channel,names)];
}
export function question(i){return rows[i%rows.length];}
export function uuid(){return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,c=>{const r=Math.random()*16|0;return(c==='x'?r:(r&3|8)).toString(16);});}
