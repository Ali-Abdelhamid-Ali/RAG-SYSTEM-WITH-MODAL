import {SharedArray} from 'k6/data';
import {config} from './config.js';
import exec from 'k6/execution';
const tokens=new SharedArray('tokens',()=>{
 const rows=open(config.tokensFile).split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
 if(!rows.length || new Set(rows).size!==rows.length)throw new Error('TOKENS_FILE must contain distinct tokens');
 return rows;
});
export function token(slot=0) {
 const stride=['contract','contract-all'].includes(exec.scenario.name)?32:1;
 const i=exec.scenario.iterationInTest*stride+slot;
 if(i>=tokens.length)throw new Error('Token budget exhausted: use a fresh student per iteration');
 return tokens[i];
}
export function actor(t){if(!/^lt-\d+$/.test(t))throw new Error('Raven journeys require synthetic lt-N tokens');return {student:t.slice(3),owner:`s${t.slice(3)}@load-test.invalid`};}
